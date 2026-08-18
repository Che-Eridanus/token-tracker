"""Grok Build / SuperGrok 订阅额度：读 ~/.grok/auth.json，拉官方 billing。

SuperGrok / SuperGrok Heavy 走统一周额度池（`/v1/billing?format=credits`，
`currentPeriod.type = USAGE_PERIOD_TYPE_WEEKLY` + `creditUsagePercent`）。
GrokBuild 只是同一池里的分摊，不能单独当配额。

失败走缓存兜底，避免 `tt status` 因网络变空白。
"""

from __future__ import annotations

import json
import os
import ssl
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

from .. import config
from .types import RateLimits, normalize_pct
from .util import grok_home, parse_iso_datetime

_BILLING_BASE = "https://cli-chat-proxy.grok.com"
_TOKEN_ENDPOINT = "https://auth.x.ai/oauth2/token"
_CACHE_NAME = "tt-grok-quota.json"
_CACHE_TTL_S = 120
_REFRESH_SKEW_S = 60
_TIMEOUT_S = 10
_UA = "token-tracker/0.6"


def quota_cache_path() -> str:
    return os.path.join(config.CONFIG_DIR, _CACHE_NAME)


def load_rate_limits() -> RateLimits | None:
    """周额度（及可选按量加油包）→ RateLimits；无登录 / 解析失败返回 None。"""
    cached = _read_cache()
    if cached and not _cache_stale(cached):
        return _limits_from_cache(cached)

    fetched = _fetch_limits()
    if fetched is not None:
        _write_cache(fetched)
        return _limits_from_cache(fetched)
    if cached:
        return _limits_from_cache(cached)
    return None


def normalize_billing(body: dict) -> dict | None:
    """把 `/v1/billing?format=credits` 或旧版 monthly 响应收成缓存字段。"""
    cfg = body.get("config") if isinstance(body, dict) else None
    if not isinstance(cfg, dict):
        return None

    period = cfg.get("currentPeriod") if isinstance(cfg.get("currentPeriod"), dict) else {}
    start_iso = _iso(period.get("start")) or _iso(cfg.get("billingPeriodStart"))
    end_iso = _iso(period.get("end")) or _iso(cfg.get("billingPeriodEnd"))
    period_type = _period_type(period.get("type")) or _infer_period(start_iso, end_iso)

    used_pct = _clamp_pct(cfg.get("creditUsagePercent"))
    if used_pct is None:
        used_pct = _sum_product_pct(cfg.get("productUsage"))
    if used_pct is None:
        limit = _val_number(cfg.get("monthlyLimit"))
        used = _val_number(cfg.get("used"))
        if limit and limit > 0 and used is not None:
            used_pct = _clamp_pct(used / limit * 100)
            period_type = period_type or "monthly"
    if (
        used_pct is None
        and period
        and (start_iso or end_iso)
        and "creditUsagePercent" not in cfg
        and "productUsage" not in cfg
    ):
        used_pct = 0.0

    if used_pct is None:
        return None

    resets_at = _iso_to_ts(end_iso)
    label = {"weekly": "7d", "monthly": "30d", "daily": "1d"}.get(period_type or "", "7d")
    plan = {"weekly": "Weekly", "monthly": "Monthly", "daily": "Daily"}.get(period_type or "", "")

    extra_pct = None
    extra_reset = None
    extra_label = "OD"
    od_cap = _val_number(cfg.get("onDemandCap"))
    od_used = _val_number(cfg.get("onDemandUsed"))
    if od_cap and od_cap > 0 and od_used is not None:
        extra_pct = _clamp_pct(od_used / od_cap * 100)
        extra_reset = resets_at

    return {
        "seven_day_pct": used_pct,
        "seven_day_resets_at": resets_at,
        "seven_day_label": label,
        "five_hour_pct": extra_pct,
        "five_hour_resets_at": extra_reset,
        "five_hour_label": extra_label,
        "plan_type": plan,
        "period_type": period_type or "",
        "fetched_at": datetime.now(UTC).timestamp(),
    }


def _limits_from_cache(data: dict) -> RateLimits | None:
    seven = data.get("seven_day_pct")
    five = data.get("five_hour_pct")
    if seven is None and five is None:
        return None
    now_ts = datetime.now(UTC).timestamp()
    return RateLimits(
        five_hour_pct=normalize_pct(five, data.get("five_hour_resets_at"), now_ts),
        five_hour_resets_at=_int_or_none(data.get("five_hour_resets_at")),
        seven_day_pct=normalize_pct(seven, data.get("seven_day_resets_at"), now_ts),
        seven_day_resets_at=_int_or_none(data.get("seven_day_resets_at")),
        plan_type=data.get("plan_type") if isinstance(data.get("plan_type"), str) else "",
        five_hour_label=data.get("five_hour_label") if isinstance(data.get("five_hour_label"), str) else "OD",
        seven_day_label=data.get("seven_day_label") if isinstance(data.get("seven_day_label"), str) else "7d",
    )


def _fetch_limits() -> dict | None:
    token = _resolve_access_token()
    if not token:
        return None
    body = _get_json(
        f"{_BILLING_BASE}/v1/billing?format=credits",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json", "User-Agent": _UA},
    )
    if body is None:
        # 过期 token：刷一次再试；非 401 再走旧接口
        if _last_http_status[0] in (401, 403):
            token = _resolve_access_token(force_refresh=True)
            if not token:
                return None
            body = _get_json(
                f"{_BILLING_BASE}/v1/billing?format=credits",
                headers={"Authorization": f"Bearer {token}", "Accept": "application/json", "User-Agent": _UA},
            )
        if body is None:
            body = _get_json(
                f"{_BILLING_BASE}/v1/billing",
                headers={"Authorization": f"Bearer {token}", "Accept": "application/json", "User-Agent": _UA},
            )
    if not isinstance(body, dict):
        return None
    return normalize_billing(body)


def _load_auth() -> tuple[Path, dict, str, dict] | None:
    path = Path(grok_home()) / "auth.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    fallback: tuple[str, dict] | None = None
    for scope, entry in data.items():
        if not isinstance(entry, dict):
            continue
        key = entry.get("key") if isinstance(entry.get("key"), str) else ""
        refresh = entry.get("refresh_token") if isinstance(entry.get("refresh_token"), str) else ""
        if key.strip():
            return path, data, scope, entry
        if refresh.strip() and _client_id(entry, scope) and fallback is None:
            fallback = (scope, entry)
    if fallback:
        return path, data, fallback[0], fallback[1]
    return None


def _resolve_access_token(force_refresh: bool = False) -> str | None:
    loaded = _load_auth()
    if loaded is None:
        return None
    path, file_data, scope, entry = loaded
    key = (entry.get("key") or "").strip() if isinstance(entry.get("key"), str) else ""
    refresh = (entry.get("refresh_token") or "").strip() if isinstance(entry.get("refresh_token"), str) else ""
    expired = _token_expired(entry.get("expires_at"))
    if key and not force_refresh and not expired:
        return key
    client_id = _client_id(entry, scope)
    if not refresh or not client_id:
        return key or None
    tokens = _refresh_tokens(refresh, client_id)
    if not tokens:
        return key or None
    _persist_tokens(path, file_data, scope, entry, tokens)
    return tokens["access_token"]


def _token_expired(raw: object) -> bool:
    ts = parse_iso_datetime(raw)
    if ts is None:
        return False
    return ts.timestamp() <= datetime.now(UTC).timestamp() + _REFRESH_SKEW_S


def _client_id(entry: dict, scope: str) -> str:
    raw = entry.get("oidc_client_id")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    if isinstance(scope, str) and "::" in scope:
        return scope.rsplit("::", 1)[-1].strip()
    return ""


def _refresh_tokens(refresh_token: str, client_id: str) -> dict | None:
    body = urllib.parse.urlencode({
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": client_id,
    }).encode()
    req = urllib.request.Request(
        _TOKEN_ENDPOINT,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
            "User-Agent": _UA,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT_S, context=ssl.create_default_context()) as resp:
            payload = json.loads(resp.read().decode())
    except (urllib.error.URLError, TimeoutError, ssl.SSLError, OSError, ValueError, json.JSONDecodeError):
        return None
    access = payload.get("access_token") if isinstance(payload, dict) else None
    if not isinstance(access, str) or not access.strip():
        return None
    nxt = payload.get("refresh_token")
    expires_in = payload.get("expires_in")
    expires_at = None
    if isinstance(expires_in, (int, float)) and expires_in > 0:
        expires_at = datetime.fromtimestamp(datetime.now(UTC).timestamp() + float(expires_in), UTC)
        expires_at = expires_at.isoformat().replace("+00:00", "Z")
    return {
        "access_token": access.strip(),
        "refresh_token": nxt.strip() if isinstance(nxt, str) and nxt.strip() else refresh_token,
        "expires_at": expires_at,
    }


def _persist_tokens(path: Path, file_data: dict, scope: str, entry: dict, tokens: dict) -> None:
    updated = dict(entry)
    updated["key"] = tokens["access_token"]
    updated["refresh_token"] = tokens["refresh_token"]
    if tokens.get("expires_at"):
        updated["expires_at"] = tokens["expires_at"]
    merged = dict(file_data)
    merged[scope] = updated
    tmp = path.with_name(path.name + f".tmp-{os.getpid()}")
    try:
        tmp.write_text(json.dumps(merged, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


_last_http_status: list[int | None] = [None]


def _get_json(url: str, headers: dict) -> dict | None:
    _last_http_status[0] = None
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT_S, context=ssl.create_default_context()) as resp:
            _last_http_status[0] = getattr(resp, "status", 200)
            data = json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        _last_http_status[0] = exc.code
        return None
    except (urllib.error.URLError, TimeoutError, ssl.SSLError, OSError, ValueError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _read_cache() -> dict | None:
    try:
        data = json.loads(Path(quota_cache_path()).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _write_cache(data: dict) -> None:
    path = Path(quota_cache_path())
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data), encoding="utf-8")
    except OSError:
        pass


def _cache_stale(data: dict) -> bool:
    fetched = data.get("fetched_at")
    if not isinstance(fetched, (int, float)):
        return True
    return datetime.now(UTC).timestamp() - fetched > _CACHE_TTL_S


def _period_type(raw: object) -> str | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    upper = raw.strip().upper()
    if "WEEK" in upper:
        return "weekly"
    if "MONTH" in upper:
        return "monthly"
    if "DAILY" in upper or upper == "DAY" or "_DAY" in upper:
        return "daily"
    return None


def _infer_period(start_iso: str | None, end_iso: str | None) -> str | None:
    start = parse_iso_datetime(start_iso) if start_iso else None
    end = parse_iso_datetime(end_iso) if end_iso else None
    if start is None or end is None or end <= start:
        return None
    days = (end - start).total_seconds() / 86_400
    if 0.5 < days <= 1.5:
        return "daily"
    if 1.5 < days <= 8:
        return "weekly"
    if 25 <= days <= 35:
        return "monthly"
    return None


def _sum_product_pct(raw: object) -> float | None:
    if not isinstance(raw, list):
        return None
    total = 0.0
    saw = False
    for item in raw:
        if not isinstance(item, dict):
            continue
        pct = _clamp_pct(item.get("usagePercent"))
        if pct is None:
            continue
        saw = True
        total += pct
    return _clamp_pct(total) if saw else None


def _val_number(raw: object) -> float | None:
    if isinstance(raw, dict) and "val" in raw:
        return _val_number(raw.get("val"))
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return float(raw)
    return None


def _clamp_pct(raw: object) -> float | None:
    if raw is None or raw == "":
        return None
    try:
        n = float(raw)
    except (TypeError, ValueError):
        return None
    if n <= 0:
        return 0.0
    if n >= 100:
        return 100.0
    return n


def _iso(raw: object) -> str | None:
    ts = parse_iso_datetime(raw)
    return ts.isoformat() if ts else None


def _iso_to_ts(raw: object) -> int | None:
    ts = parse_iso_datetime(raw)
    return int(ts.timestamp()) if ts else None


def _int_or_none(raw: object) -> int | None:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    return int(raw)
