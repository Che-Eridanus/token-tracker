"""Grok SuperGrok / SuperGrok Heavy 周额度：billing 解析 + 缓存。"""

import contextlib
import json
from datetime import UTC, datetime, timedelta

from token_tracker.adapters import grok_limits
from token_tracker.adapters.types import RateLimits, StatusSummary
from token_tracker.ui.console import capture_console
from token_tracker.ui.status import render_status


def _weekly_body(**overrides):
    cfg = {
        "currentPeriod": {
            "type": "USAGE_PERIOD_TYPE_WEEKLY",
            "start": "2026-08-14T09:03:51.310056+00:00",
            "end": "2026-08-21T09:03:51.310056+00:00",
        },
        "creditUsagePercent": 2.0,
        "onDemandCap": {"val": 0},
        "onDemandUsed": {"val": 0},
        "productUsage": [
            {"product": "GrokBuild", "usagePercent": 2.0},
            {"product": "GrokImagine"},
        ],
        "isUnifiedBillingUser": True,
        "billingPeriodStart": "2026-08-14T09:03:51.310056+00:00",
        "billingPeriodEnd": "2026-08-21T09:03:51.310056+00:00",
    }
    cfg.update(overrides)
    return {"config": cfg}


def test_normalize_supergrok_heavy_weekly_pool():
    # 实测 SuperGrok Heavy：统一周额度池 + GrokBuild 分摊；配额条用总池 2%，不是产品分摊
    data = grok_limits.normalize_billing(_weekly_body())
    assert data is not None
    assert data["period_type"] == "weekly"
    assert data["plan_type"] == "Weekly"
    assert data["seven_day_pct"] == 2.0
    assert data["seven_day_label"] == "7d"
    assert data["five_hour_pct"] is None  # onDemandCap=0 不占 5h 行
    reset = datetime.fromtimestamp(data["seven_day_resets_at"], UTC)
    assert reset.day == 21 and reset.month == 8


def test_normalize_sums_product_usage_when_overall_missing():
    data = grok_limits.normalize_billing(_weekly_body(
        creditUsagePercent=None,
        productUsage=[
            {"product": "GrokBuild", "usagePercent": 17},
            {"product": "GrokChat", "usagePercent": 1},
        ],
    ))
    assert data is not None
    assert data["seven_day_pct"] == 18.0


def test_normalize_legacy_monthly_credits():
    data = grok_limits.normalize_billing({
        "config": {
            "monthlyLimit": {"val": 150_000},
            "used": {"val": 4_625},
            "onDemandCap": {"val": 0},
            "billingPeriodStart": "2026-08-01T00:00:00+00:00",
            "billingPeriodEnd": "2026-09-01T00:00:00+00:00",
        }
    })
    assert data is not None
    assert data["period_type"] == "monthly"
    assert data["seven_day_label"] == "30d"
    assert data["seven_day_pct"] == 4625 / 150_000 * 100


def test_normalize_on_demand_secondary_window():
    data = grok_limits.normalize_billing(_weekly_body(
        onDemandCap={"val": 50},
        onDemandUsed={"val": 25},
    ))
    assert data is not None
    assert data["five_hour_pct"] == 50.0
    assert data["five_hour_label"] == "OD"


def test_load_rate_limits_uses_fresh_cache(tmp_path, monkeypatch):
    cache = tmp_path / "tt-grok-quota.json"
    cache.write_text(json.dumps({
        "seven_day_pct": 12.0,
        "seven_day_resets_at": int((datetime.now(UTC) + timedelta(days=3)).timestamp()),
        "seven_day_label": "7d",
        "plan_type": "Weekly",
        "fetched_at": datetime.now(UTC).timestamp(),
    }), encoding="utf-8")
    monkeypatch.setattr(grok_limits, "quota_cache_path", lambda: str(cache))
    monkeypatch.setattr(grok_limits, "_fetch_limits", lambda: (_ for _ in ()).throw(AssertionError("should not fetch")))
    rl = grok_limits.load_rate_limits()
    assert rl is not None
    assert rl.seven_day_pct == 12.0
    assert rl.seven_day_label == "7d"
    assert rl.plan_type == "Weekly"


def test_load_rate_limits_falls_back_to_stale_cache(tmp_path, monkeypatch):
    cache = tmp_path / "tt-grok-quota.json"
    cache.write_text(json.dumps({
        "seven_day_pct": 33.0,
        "seven_day_resets_at": int((datetime.now(UTC) + timedelta(days=1)).timestamp()),
        "seven_day_label": "7d",
        "plan_type": "Weekly",
        "fetched_at": datetime.now(UTC).timestamp() - 10_000,
    }), encoding="utf-8")
    monkeypatch.setattr(grok_limits, "quota_cache_path", lambda: str(cache))
    monkeypatch.setattr(grok_limits, "_fetch_limits", lambda: None)
    rl = grok_limits.load_rate_limits()
    assert rl is not None and rl.seven_day_pct == 33.0


def test_load_rate_limits_none_without_auth_or_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(grok_limits, "quota_cache_path", lambda: str(tmp_path / "missing.json"))
    monkeypatch.setattr(grok_limits, "_fetch_limits", lambda: None)
    assert grok_limits.load_rate_limits() is None


def test_render_status_grok_weekly_quota(monkeypatch):
    monkeypatch.setattr("token_tracker.ui.status.forced_color_console", contextlib.nullcontext)
    future = int((datetime.now(UTC) + timedelta(days=3)).timestamp())
    rl = {"grok": RateLimits(
        seven_day_pct=2.0,
        seven_day_resets_at=future,
        seven_day_label="7d",
        plan_type="Weekly",
    )}
    per_agent = {"grok": StatusSummary(total_tokens=1_000_000, cost_usd=11.1)}
    with capture_console(160) as buf:
        render_status(StatusSummary(total_tokens=1_000_000, cost_usd=11.1, session_count=1),
                      per_agent, rl, [], ["Grok Build"])
    out = buf.getvalue()
    assert "Rate Limits" in out
    assert "Grok Build" in out
    assert "7d" in out and "2%" in out
    assert "Weekly" in out
    assert "5h" not in out  # SuperGrok Heavy 只有周额度
