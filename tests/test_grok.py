"""Grok Build adapter：updates.jsonl 的 turn_completed.usage → UsageEntry。

布局：`<GROK_HOME>/sessions/<urlencoded-cwd>/<session-id>/updates.jsonl` + summary.json。
"""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import quote

import pytest

from token_tracker.adapters import grok
from token_tracker.adapters.util import parse_epoch, parse_iso_datetime


def _ts(seconds_ago: float = 60) -> int:
    return int((datetime.now(UTC) - timedelta(seconds=seconds_ago)).timestamp())


def _turn(
    seconds_ago: float = 60,
    prompt_id: str = "p1",
    model: str = "grok-4.6-build",
    **usage: object,
) -> dict:
    payload = {
        "inputTokens": 0,
        "outputTokens": 0,
        "cachedReadTokens": 0,
        "cacheCreationTokens": 0,
        "reasoningTokens": 0,
        "costUsdTicks": 0,
        **usage,
    }
    payload["modelUsage"] = {
        model: {
            "inputTokens": payload["inputTokens"],
            "outputTokens": payload["outputTokens"],
            "cachedReadTokens": payload["cachedReadTokens"],
            "cacheCreationTokens": payload["cacheCreationTokens"],
            "totalTokens": int(payload["inputTokens"]) + int(payload["outputTokens"]),
        }
    }
    return {
        "timestamp": _ts(seconds_ago),
        "method": "session/update",
        "params": {
            "sessionId": "sid",
            "update": {
                "sessionUpdate": "turn_completed",
                "prompt_id": prompt_id,
                "usage": payload,
            },
        },
    }


def _write_session(
    sessions_dir: Path,
    sid: str,
    rows: list[dict],
    cwd: str = "",
    model: str = "grok-4.6",
) -> Path:
    encoded = quote(cwd or str(sessions_dir / "proj"), safe="")
    session_dir = sessions_dir / encoded / sid
    session_dir.mkdir(parents=True, exist_ok=True)
    updates = session_dir / "updates.jsonl"
    with open(updates, "w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row) + "\n")
    summary = {
        "info": {"id": sid, "cwd": cwd},
        "current_model_id": model,
        "updated_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z",
        "head_branch": "main",
    }
    (session_dir / "summary.json").write_text(json.dumps(summary), encoding="utf-8")
    return updates


def _load(sessions_dir: Path, hours_back: int = 0, monkeypatch=None) -> list:
    if monkeypatch is not None:
        monkeypatch.setattr(grok, "SESSIONS_DIR", str(sessions_dir))
    return grok.load_entries(hours_back)


def test_detect_requires_grok_home(tmp_path, monkeypatch):
    monkeypatch.setattr(grok, "GROK_DIR", str(tmp_path / "missing"))
    assert grok.detect() is None
    home = tmp_path / ".grok"
    home.mkdir()
    monkeypatch.setattr(grok, "GROK_DIR", str(home))
    info = grok.detect()
    assert info is not None and info.id == "grok" and info.name == "Grok Build"


def test_turn_completed_becomes_entries(tmp_path, monkeypatch):
    sessions_dir = tmp_path / "sessions"
    proj = tmp_path / "myproj"
    proj.mkdir()
    _write_session(sessions_dir, "sess-1", [
        {"timestamp": _ts(200), "method": "session/update",
         "params": {"update": {"sessionUpdate": "user_message_chunk",
                               "content": {"type": "text", "text": "hi"}}}},
        _turn(120, "p1", inputTokens=355918, outputTokens=4722,
              cachedReadTokens=284800, costUsdTicks=532045600),
        _turn(60, "p2", inputTokens=1000, outputTokens=50,
              cachedReadTokens=200, costUsdTicks=1_000_000_000),
    ], cwd=str(proj))

    entries = _load(sessions_dir, monkeypatch=monkeypatch)
    assert len(entries) == 2
    first, second = entries
    assert first.agent_id == "grok"
    assert first.session_id == "sess-1"
    assert first.model == "grok-4.6-build"
    assert first.project == "myproj"
    assert first.input_tokens == 355918 - 284800
    assert first.output_tokens == 4722
    assert first.cache_read_tokens == 284800
    assert first.cost_usd == pytest.approx(532045600 / 1_000_000_000)
    assert first.dedup_key != second.dedup_key
    assert second.input_tokens == 800
    assert second.cost_usd == pytest.approx(1.0)


def test_zero_usage_and_malformed_skipped(tmp_path, monkeypatch):
    sessions_dir = tmp_path / "sessions"
    updates = _write_session(sessions_dir, "sess-1", [
        _turn(60, "zero", inputTokens=0, outputTokens=0),
        _turn(50, "ok", inputTokens=10, outputTokens=1),
    ])
    with open(updates, "a", encoding="utf-8") as f:
        f.write("not json\n")
        f.write(json.dumps({"timestamp": _ts(40), "params": {"update": {"sessionUpdate": "turn_completed"}}}) + "\n")

    entries = _load(sessions_dir, monkeypatch=monkeypatch)
    assert len(entries) == 1
    assert entries[0].input_tokens == 10


def test_hours_back_cutoff_filters_old_turns(tmp_path, monkeypatch):
    sessions_dir = tmp_path / "sessions"
    _write_session(sessions_dir, "sess-1", [
        _turn(3600 * 10, "old", inputTokens=100, outputTokens=1),
        _turn(60, "new", inputTokens=200, outputTokens=1),
    ])
    entries = _load(sessions_dir, hours_back=1, monkeypatch=monkeypatch)
    assert len(entries) == 1
    assert entries[0].input_tokens == 200


def test_project_falls_back_to_urlencoded_cwd(tmp_path, monkeypatch):
    sessions_dir = tmp_path / "sessions"
    encoded = quote(str(tmp_path / "fallback-proj"), safe="")
    session_dir = sessions_dir / encoded / "sess-x"
    session_dir.mkdir(parents=True)
    (session_dir / "updates.jsonl").write_text(
        json.dumps(_turn(60, "p", inputTokens=5, outputTokens=1)) + "\n", encoding="utf-8"
    )
    # 无 summary.json → 解码父目录名
    entries = _load(sessions_dir, monkeypatch=monkeypatch)
    assert len(entries) == 1
    assert entries[0].project == "fallback-proj"


def test_current_session_id_prefers_env(monkeypatch):
    monkeypatch.setenv("GROK_SESSION_ID", "from-env")
    assert grok.current_session_id_for_cwd() == "from-env"


def test_current_session_id_for_cwd(tmp_path, monkeypatch):
    monkeypatch.delenv("GROK_SESSION_ID", raising=False)
    sessions_dir = tmp_path / "sessions"
    proj = tmp_path / "here"
    proj.mkdir()
    _write_session(sessions_dir, "old", [_turn(120, "a", inputTokens=1)], cwd=str(proj))
    newer = sessions_dir / quote(str(proj), safe="") / "new" / "summary.json"
    data = json.loads((sessions_dir / quote(str(proj), safe="") / "old" / "summary.json").read_text())
    data["info"]["id"] = "new"
    data["updated_at"] = (datetime.now(UTC) + timedelta(seconds=10)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    newer.parent.mkdir(parents=True, exist_ok=True)
    newer.write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setattr(grok, "SESSIONS_DIR", str(sessions_dir))
    monkeypatch.chdir(proj)
    assert grok.current_session_id_for_cwd() == "new"


def test_parse_epoch_seconds_and_millis():
    sec = parse_epoch(1_787_017_650)
    assert sec is not None and sec.year == 2026
    ms = parse_epoch(1_787_017_650_020)
    assert ms is not None and ms.year == 2026
    assert parse_epoch("bad") is None


def test_load_rate_limits_delegates(monkeypatch):
    from token_tracker.adapters.types import RateLimits
    sent = RateLimits(seven_day_pct=2.0, seven_day_label="7d", plan_type="Weekly")
    monkeypatch.setattr("token_tracker.adapters.grok_limits.load_rate_limits", lambda: sent)
    assert grok.load_rate_limits() is sent


def test_parse_iso_datetime_trims_nanos():
    ts = parse_iso_datetime("2026-08-18T03:21:43.629239600Z")
    assert ts is not None and ts.year == 2026 and ts.month == 8
    assert parse_iso_datetime("") is None
    assert parse_iso_datetime(12) is None
