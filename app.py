#!/usr/bin/env python3
"""Cherry Studio 模型可用性看板。

后台定时通过 Cherry Studio 的 API 网关（默认 http://127.0.0.1:23333/v1）给每个已启用模型发一条
max_tokens=1 的最小请求，把结果写入 SQLite，并提供一个网页看板展示
不同时段的可用性。只依赖 Python 标准库。
"""
import hashlib
import json
import math
import os
import re
import sqlite3
import statistics
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get("AVAIL_DB", BASE_DIR / "availability.sqlite3"))
TELEGRAM_CONFIG = Path(os.environ.get("TELEGRAM_CONFIG", BASE_DIR / "telegram.json"))
PRICING_FILE = Path(os.environ.get("PRICING_FILE", BASE_DIR / "pricing.json"))
CAPABILITY_FILE = Path(os.environ.get("CAPABILITY_FILE", BASE_DIR / "capability.json"))


def _env_int(name, default):
    try:
        return int(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default


def _env_float(name, default):
    try:
        return float(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default




HOST = os.environ.get("HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "8765"))

CONFIG_SCHEMA = {
    "probe_interval_seconds": {"type": "int", "min": 30, "max": 86400},
    "probe_timeout_seconds": {"type": "float", "min": 3, "max": 300},
    "probe_workers": {"type": "int", "min": 1, "max": 32},
    "fetch_workers": {"type": "int", "min": 1, "max": 32},
    "quota_ttl_seconds": {"type": "int", "min": 10, "max": 86400},
    "pricing_ttl_seconds": {"type": "int", "min": 30, "max": 86400},
    "retention_days": {"type": "int", "min": 0, "max": 3650},
    "model_fail_threshold": {"type": "int", "min": 1, "max": 10},
    "gateway_base": {"type": "url"},
    "telegram_enabled": {"type": "bool"},
    "telegram_chat_ids": {"type": "chat_ids"},
    "telegram_notify_recovery": {"type": "bool"},
    "telegram_threshold_deepseek": {"type": "float", "min": 0, "max": 1e9},
    "telegram_threshold_teamorouter": {"type": "float", "min": 0, "max": 1e9},
    "telegram_threshold_amd": {"type": "float", "min": 0, "max": 100},
    "telegram_threshold_zhipu": {"type": "float", "min": 0, "max": 100},
    "telegram_threshold_zhipu_balance": {"type": "float", "min": 0, "max": 1e9},
}
SECRET_CONFIG_KEYS = ("telegram_bot_token", "gateway_api_key")


def _default_config():
    return {
        "probe_interval_seconds": _env_int("PROBE_INTERVAL_SECONDS", 600),
        "probe_timeout_seconds": _env_float("PROBE_TIMEOUT_SECONDS", 45),
        "probe_workers": _env_int("PROBE_WORKERS", 6),
        "fetch_workers": _env_int("FETCH_WORKERS", 8),
        "quota_ttl_seconds": _env_int("QUOTA_TTL_SECONDS", 180),
        "pricing_ttl_seconds": _env_int("PRICING_TTL_SECONDS", 600),
        "retention_days": _env_int("RETENTION_DAYS", 0),
        "model_fail_threshold": _env_int("MODEL_FAIL_THRESHOLD", 2),
        "gateway_base": (os.environ.get("GATEWAY_BASE") or "").strip().rstrip("/"),
        "gateway_api_key": "",
        "providers": [],
        "telegram_enabled": False,
        "telegram_bot_token": "",
        "telegram_chat_ids": "",
        "telegram_notify_recovery": True,
        "telegram_threshold_deepseek": 5.0,
        "telegram_threshold_teamorouter": 2.0,
        "telegram_threshold_amd": 20.0,
        "telegram_threshold_zhipu": 10.0,
        "telegram_threshold_zhipu_balance": 5.0,
    }




def _legacy_telegram_overlay():
    """兼容旧的 telegram.json：仅在配置页尚未保存对应项时作为默认值。"""
    try:
        with open(TELEGRAM_CONFIG, encoding="utf-8") as f:
            raw = json.load(f)
    except Exception:
        return {}
    if not isinstance(raw, dict):
        return {}
    out = {}
    if "enabled" in raw:
        out["telegram_enabled"] = bool(raw.get("enabled"))
    if raw.get("bot_token"):
        out["telegram_bot_token"] = str(raw["bot_token"]).strip()
    cids = raw.get("chat_ids")
    if isinstance(cids, list):
        out["telegram_chat_ids"] = ",".join(str(c).strip() for c in cids if str(c).strip())
    elif isinstance(cids, str):
        out["telegram_chat_ids"] = cids
    if "notify_recovery" in raw:
        out["telegram_notify_recovery"] = bool(raw.get("notify_recovery"))
    th = raw.get("thresholds") or {}
    mapping = {
        "deepseek": "telegram_threshold_deepseek",
        "teamorouter": "telegram_threshold_teamorouter",
        "amd": "telegram_threshold_amd",
        "zhipu": "telegram_threshold_zhipu",
        "zhipu_balance": "telegram_threshold_zhipu_balance",
    }
    for k, cfg_key in mapping.items():
        item = th.get(k)
        if isinstance(item, dict) and item.get("min") is not None:
            try:
                out[cfg_key] = float(item["min"])
            except (TypeError, ValueError):
                pass
    return out


def _specify_value(key, val):
    """按 CONFIG_SCHEMA 规范化单个配置值；非法时抛出 ValueError。"""
    spec = CONFIG_SCHEMA[key]
    typ = spec["type"]
    if typ == "bool":
        if isinstance(val, bool):
            return val
        if isinstance(val, (int, float)):
            return bool(val)
        s = str(val).strip().lower()
        return s in ("1", "true", "yes", "on")
    if typ == "int":
        try:
            v = int(float(val))
        except (TypeError, ValueError):
            raise ValueError("需为整数")
        if v < spec["min"] or v > spec["max"]:
            raise ValueError(f"需在 {spec['min']}–{spec['max']} 之间")
        return v
    if typ == "float":
        try:
            v = float(val)
        except (TypeError, ValueError):
            raise ValueError("需为数字")
        if not math.isfinite(v) or v < spec["min"] or v > spec["max"]:
            raise ValueError(f"需在 {spec['min']}–{spec['max']} 之间")
        return v
    if typ == "chat_ids":
        if isinstance(val, list):
            parts = [str(x).strip() for x in val]
        else:
            parts = [x.strip() for x in re.split(r"[,\s]+", str(val or "")) if x.strip()]
        parts = [p for p in parts if p]
        if len(parts) > 50:
            raise ValueError("Chat ID 数量过多")
        return ",".join(parts)
    if typ == "url":
        s = str(val or "").strip().rstrip("/")
        if not s:
            return ""
        if not re.match(r"^https?://[^\s/]+", s):
            raise ValueError("需以 http:// 或 https:// 开头")
        return s
    if typ == "path":
        return str(Path(str(val or "").strip()).expanduser()) if str(val or "").strip() else ""
    return str(val if val is not None else "")

_lock = threading.Lock()
_state = {
    "probing": False,
    "gateway_ok": None,
    "last_probe": None,
    "last_error": None,
}
_quota_lock = threading.Lock()
_quota_refresh_lock = threading.Lock()
_quota_state = {"fetched_at": 0, "providers": [], "fingerprint": None}
_pricing_lock = threading.Lock()
_pricing_refresh_lock = threading.Lock()
_pricing_state = {"fetched_at": 0, "providers": []}
_config_lock = threading.Lock()
_config_cache = None
_scheduler_wake = threading.Event()

# 访问 API 网关的请求不走代理（网关通常在内网）；外部平台请求走环境变量里的代理
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_ext_opener = urllib.request.build_opener()


class _FetchLimiter:
    """限制余额/价格等外部 HTTP 请求的实际并发连接数（可在配置页运行时调整）。"""

    def __init__(self):
        self._cond = threading.Condition()
        self._active = 0

    def limit(self):
        try:
            v = int(get_config().get("fetch_workers") or 8)
        except Exception:
            v = 8
        return max(1, min(32, v))

    def acquire(self):
        with self._cond:
            while self._active >= self.limit():
                self._cond.wait(timeout=0.5)
            self._active += 1

    def release(self):
        with self._cond:
            self._active = max(0, self._active - 1)
            self._cond.notify_all()

    def wake(self):
        with self._cond:
            self._cond.notify_all()


_fetch_limiter = _FetchLimiter()


def _fetch_pool_size(n):
    return max(1, min(max(1, n), int(get_config().get("fetch_workers") or 8), 32))


@contextmanager
def db():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db():
    with db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS probes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts INTEGER NOT NULL,
                model_id TEXT NOT NULL,
                status INTEGER NOT NULL,
                ok INTEGER NOT NULL,
                latency_ms INTEGER,
                error TEXT DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS idx_probes_model_ts ON probes(model_id, ts);
            CREATE INDEX IF NOT EXISTS idx_probes_ts ON probes(ts);
            CREATE TABLE IF NOT EXISTS models (
                model_id TEXT PRIMARY KEY,
                provider_id TEXT,
                provider TEXT,
                model TEXT,
                owned_by TEXT,
                first_seen INTEGER,
                last_seen INTEGER
            );
            CREATE TABLE IF NOT EXISTS notify_state (
                key TEXT PRIMARY KEY,
                value TEXT,
                updated_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS usage_daily (
                provider_id TEXT NOT NULL,
                day TEXT NOT NULL,
                requests INTEGER,
                tokens INTEGER,
                cost REAL,
                currency TEXT DEFAULT '',
                source TEXT DEFAULT '',
                updated_at INTEGER NOT NULL,
                PRIMARY KEY (provider_id, day)
            );
            CREATE TABLE IF NOT EXISTS balance_samples (
                provider_id TEXT NOT NULL,
                ts INTEGER NOT NULL,
                balance REAL NOT NULL,
                currency TEXT DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS idx_balance_samples ON balance_samples(provider_id, ts);
            """
        )
        cols = {r["name"] for r in conn.execute("pragma table_info(probes)")}
        if "route" not in cols:  # 探测路径：direct 直连服务商 / gateway 经网关
            conn.execute("alter table probes add column route text default ''")


def _read_db_settings():
    out = {}
    try:
        with db() as conn:
            for r in conn.execute("select key, value from settings"):
                key = r["key"]
                if key not in CONFIG_SCHEMA and key not in SECRET_CONFIG_KEYS and key != "providers":
                    continue
                try:
                    out[key] = json.loads(r["value"])
                except Exception:
                    pass
    except Exception:
        pass
    return out


def invalidate_config_cache():
    global _config_cache
    with _config_lock:
        _config_cache = None


def get_config():
    """有效配置：环境变量默认值 < 旧 telegram.json < 配置页保存到 SQLite 的值。"""
    global _config_cache
    with _config_lock:
        if _config_cache is not None:
            return dict(_config_cache)
    cfg = _default_config()
    cfg.update(_legacy_telegram_overlay())
    for key, val in _read_db_settings().items():
        if key == "providers":
            cfg[key] = val if isinstance(val, list) else []
            continue
        if key in SECRET_CONFIG_KEYS:
            cfg[key] = str(val or "")
            continue
        try:
            cfg[key] = _specify_value(key, val)
        except Exception:
            pass
    with _config_lock:
        _config_cache = cfg
    return dict(cfg)


















GATEWAY_ERR_PREFIX = "API 网关"
# 历史探测记录里可能还是旧文案，判断「网关整体异常」时一并识别
GATEWAY_ERR_MARKERS = (
    "API 网关不可达", "API 网关鉴权失败", "API 网关拒绝访问", "API 网关拒绝局域网访问", "API 网关返回错误",
    "本地网关不可达", "本地网关鉴权失败", "本地网关拒绝访问", "本地网关拒绝局域网访问", "本地网关返回错误",
)


def get_gateway_base(cfg=None):
    cfg = cfg or get_config()
    g = (cfg.get("gateway_base") or "").strip().rstrip("/")
    return g or "http://127.0.0.1:23333/v1"


def get_gateway_key(cfg=None):
    cfg = cfg or get_config()
    return (str(cfg.get("gateway_api_key") or "") or os.environ.get("CS_API_KEY") or "").strip()


def _gateway_error_hint(cfg, gateway):
    return (
        f"API 网关不可达（{gateway}）：请确认 Cherry Studio 正在运行并已开启 API 网关"
        "（网关在其他机器上时需允许局域网访问），并检查网关地址与密钥"
    )


def _gateway_error_message(cfg, gateway, exc=None):
    if isinstance(exc, urllib.error.HTTPError):
        body = ""
        try:
            body = exc.read().decode("utf-8", "replace")[:300]
        except Exception:
            pass
        low = body.lower()
        if exc.code in (401, 403):
            if "lan" in low and ("forbidden" in low or "not reachable" in low):
                return (
                    "API 网关拒绝局域网访问（HTTP 403）：请在 Cherry Studio 的「设置 → API 网关」中"
                    "开启允许其他设备通过局域网访问，并确认网关处于运行状态后重试"
                )
            if exc.code == 401 or "unauthorized" in low or "invalid api key" in low:
                return (
                    f"API 网关鉴权失败（HTTP {exc.code}）：网关密钥无效，"
                    "请在配置页填写正确的网关密钥"
                )
            return (
                "API 网关拒绝访问（HTTP 403）：请检查网关密钥，"
                "并确认网关已允许来自本服务所在机器的访问"
            )
        return f"API 网关返回错误 HTTP {exc.code}（{gateway}）"
    hint = _gateway_error_hint(cfg, gateway)
    if exc is not None:
        return f"{hint}（{str(exc)[:160]}）"
    return hint


def fetch_models(key, gateway=None):
    gateway = (gateway or get_gateway_base()).rstrip("/")
    req = urllib.request.Request(
        gateway + "/models", headers={"Authorization": "Bearer " + (key or "")}
    )
    with _opener.open(req, timeout=15) as r:
        data = json.loads(r.read().decode("utf-8"))
    return data.get("data", [])


# ---------------------------------------------------------------------------
# 平台剩余用量 / 余额
# ---------------------------------------------------------------------------

def http_get_json(url, key, timeout=8):
    headers = {"Accept": "application/json", "User-Agent": "CherryModelAvailability/1.0"}
    if key:
        headers["Authorization"] = "Bearer " + key
    req = urllib.request.Request(url, headers=headers)
    _fetch_limiter.acquire()
    try:
        with _ext_opener.open(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    finally:
        _fetch_limiter.release()


def http_get_text(url, timeout=15):
    req = urllib.request.Request(
        url,
        headers={"Accept": "text/plain, text/markdown, */*", "User-Agent": "CherryModelAvailability/1.0"},
    )
    _fetch_limiter.acquire()
    try:
        with _ext_opener.open(req, timeout=timeout) as r:
            return r.read().decode("utf-8", "replace")
    finally:
        _fetch_limiter.release()


def _num(s):
    m = re.search(r"-?\d+(?:\.\d+)?", str(s or ""))
    return float(m.group(0)) if m else None










def _fmt_money(value, currency=None):
    try:
        x = float(value)
    except (TypeError, ValueError):
        return str(value)
    sym = {"USD": "$", "CNY": "¥", "RMB": "¥"}.get((currency or "").upper(), "")
    s = f"{x:,.2f}" if (abs(x) >= 0.01 or x == 0) else f"{x:.4f}"
    return f"{sym}{s}" if sym else f"{s} {currency or ''}".strip()


def _fmt_tokens(n):
    try:
        x = float(n)
    except (TypeError, ValueError):
        return str(n)
    if x >= 1e8:
        return f"{x / 1e8:.2f} 亿"
    if x >= 1e4:
        return f"{x / 1e4:.1f} 万"
    return f"{int(x):,}"


TOPUP_LINKS = {
    "deepseek": {"url": "https://platform.deepseek.com/top_up", "label": "去充值"},
    "zhipu": {"url": "https://open.bigmodel.cn/finance-center/finance/pay", "label": "去充值"},
    "radeon-cloud": {"url": "https://developer.amd.com.cn/radeon/activity", "label": "积分与用量"},
    "jina": {"url": "https://jina.ai/zh-CN/api-dashboard/pricing/", "label": "去充值"},
    "cherryin": {"url": "https://open.cherryin.ai/console/topup", "label": "去充值"},
}


def topup_for(p):
    if p.get("preset") == "teamorouter" or "teamorouter.com" in (p.get("base") or "").lower():
        return {"url": "https://teamorouter.com/dashboard", "label": "充值 / 控制台"}
    return TOPUP_LINKS.get(p.get("preset")) or TOPUP_LINKS.get(p.get("id"))


def quota_entry(p, kind, label, value, sub, bar=None, details=None, status="ok", error="", alert=None):
    t = topup_for(p) or {}
    return {
        "provider_id": p["id"],
        "name": p["name"],
        "preset": p["preset"],
        "kind": kind,
        "status": status,
        "headline_label": label,
        "headline": value,
        "sub": sub,
        "topup_url": t.get("url"),
        "topup_label": t.get("label"),
        "bar": bar,
        "details": details or [],
        "error": error,
        "alert": alert,
        "updated_at": int(time.time()),
    }


def quota_deepseek(p):
    d = http_get_json("https://api.deepseek.com/user/balance", p["key"])
    infos = d.get("balance_infos") or []
    if not infos:
        raise RuntimeError("接口未返回余额信息")
    first = infos[0]
    cur = first.get("currency", "CNY")
    details = []
    for extra in infos[1:]:
        c = extra.get("currency", "")
        details.append({"label": f"其他余额（{c}）", "value": _fmt_money(extra.get("total_balance", 0), c)})
    sub = (
        f"充值 {_fmt_money(first.get('topped_up_balance', 0), cur)}"
        f" · 赠送 {_fmt_money(first.get('granted_balance', 0), cur)}"
    )
    if d.get("is_available") is False:
        sub += " · 余额不足"
    alert = None
    try:
        alert = {"kind": "balance", "currency": cur, "value": float(first.get("total_balance", 0)), "threshold_key": "deepseek"}
    except (TypeError, ValueError):
        pass
    return quota_entry(p, "balance", "账户余额", _fmt_money(first.get("total_balance", 0), cur), sub, None, details, alert=alert)


def quota_teamorouter(p):
    base = (p.get("base") or "https://api.teamorouter.com/v1").rstrip("/")
    root = base[:-3] if base.endswith("/v1") else base
    now = int(time.time())
    lt = time.localtime()
    start = int(time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1)))
    # 余额、今日用量、今日花费三个请求并发发出，减少串行等待
    with ThreadPoolExecutor(max_workers=_fetch_pool_size(3)) as ex:
        f_bal = ex.submit(http_get_json, root + "/v1/billing/balance", p["key"])
        f_usage = ex.submit(http_get_json, f"{root}/v1/usage?start_time={start}&end_time={now}", p["key"])
        f_costs = ex.submit(http_get_json, f"{root}/v1/billing/costs?start_time={start}&end_time={now}", p["key"])
        bal = f_bal.result()
        b = bal.get("balance") or {}
        cur = b.get("currency", "USD")
        details = []
        try:
            usage = f_usage.result()
            costs = f_costs.result()
            u = usage.get("usage") or {}
            ca = costs.get("total_amount") or {}
            details = [
                {"label": "今日已用", "value": _fmt_money(ca.get("value", 0), ca.get("currency", cur))},
                {"label": "今日请求", "value": f"{costs.get('requests', usage.get('requests', 0))} 次"},
                {"label": "今日 tokens", "value": _fmt_tokens(u.get("total_tokens", 0))},
            ]
        except Exception:
            details = [{"label": "今日用量", "value": "获取失败"}]
    alert = None
    try:
        alert = {"kind": "balance", "currency": cur, "value": float(b.get("value", 0)), "threshold_key": "teamorouter"}
    except (TypeError, ValueError):
        pass
    return quota_entry(
        p, "balance", "账户余额", _fmt_money(b.get("value", 0), cur),
        f"预付余额（{cur}）· 按量计费", None, details, alert=alert,
    )


def quota_amd(p):
    d = http_get_json("https://developer.amd.com.cn/radeon/api/v1/usage", p["key"])
    try:
        limit = float(d.get("daily_cost_limit_usd") or 0)
    except (TypeError, ValueError):
        limit = 0.0
    try:
        used = float(d.get("daily_cost_used_usd") or 0)
    except (TypeError, ValueError):
        used = 0.0
    try:
        remain = float(d.get("daily_cost_remaining_usd"))
    except (TypeError, ValueError):
        remain = max(limit - used, 0.0)
    use_pct = (used / limit * 100) if limit else 0.0
    remain_pct = (remain / limit * 100) if limit else None
    bar = None
    if remain_pct is not None:
        tone = "green" if remain_pct >= 50 else ("amber" if remain_pct >= 20 else "red")
        bar = {"percent": round(remain_pct, 1), "tone": tone}
    today = d.get("today") or {}
    details = [
        {"label": "今日已用", "value": _fmt_money(used, "USD")},
        {"label": "今日请求", "value": f"{today.get('requests', 0)} 次"},
    ]
    if today.get("total_tokens"):
        details.append({"label": "今日 tokens", "value": _fmt_tokens(today.get("total_tokens"))})
    ra = d.get("daily_reset_at")
    if ra:
        try:
            dt = datetime.fromisoformat(str(ra).replace("Z", "+00:00")).astimezone()
            details.append({"label": "下次重置", "value": dt.strftime("%m-%d %H:%M")})
        except Exception:
            pass
    sub = f"每日上限 {_fmt_money(limit, 'USD')} · 已用 {use_pct:.2f}%" if limit else "每日额度"
    alert = None
    if remain_pct is not None:
        alert = {"kind": "percent", "value": round(remain_pct, 1), "threshold_key": "amd", "desc": "今日额度剩余"}
    return quota_entry(p, "quota", "今日额度剩余", _fmt_money(remain, "USD"), sub, bar, details, alert=alert)


def quota_zhipu(p):
    # 账户余额与资源包列表并发查询
    with ThreadPoolExecutor(max_workers=_fetch_pool_size(2)) as ex:
        f_acct = ex.submit(
            http_get_json,
            "https://open.bigmodel.cn/api/biz/account/query-customer-account-report",
            p["key"],
        )
        f_packs = ex.submit(
            http_get_json,
            "https://open.bigmodel.cn/api/biz/tokenAccounts/list/my",
            p["key"],
        )
        acct = f_acct.result()
        if acct.get("success") is False or (acct.get("code") not in (None, 200)):
            raise RuntimeError(acct.get("msg") or "账户接口返回异常")
        ad = acct.get("data") or {}
        try:
            balance = float(ad.get("availableBalance") if ad.get("availableBalance") is not None else (ad.get("balance") or 0))
        except (TypeError, ValueError):
            balance = 0.0
        packs = []
        try:
            pk = f_packs.result()
            packs = [
                r for r in (pk.get("rows") or [])
                if r.get("displayStatus") == "ACTIVE" or r.get("status") == "EFFECTIVE"
            ]
        except Exception:
            packs = []
    token_packs = [r for r in packs if r.get("consumeType") == "TOKENS"]
    times_packs = [r for r in packs if r.get("consumeType") == "TIMES"]
    rem_tok = sum(float(r.get("tokenBalance") or r.get("availableBalance") or 0) for r in token_packs)
    tot_tok = sum(float(r.get("tokensMagnitude") or 0) for r in token_packs)
    rem_times = sum(float(r.get("availableBalance") or 0) for r in times_packs)

    def clean(name):
        name = name or "资源包"
        return name.split("】")[-1] if "】" in name else name

    details = []
    for r in token_packs + times_packs:
        rem = float(r.get("tokenBalance") or r.get("availableBalance") or 0)
        tot = float(r.get("tokensMagnitude") or 0)
        if r.get("consumeType") == "TIMES":
            val = f"剩 {int(rem)} / {int(tot)} 次"
        else:
            val = f"剩 {_fmt_tokens(rem)} / {_fmt_tokens(tot)}" if tot else f"剩 {_fmt_tokens(rem)}"
        details.append({"label": clean(r.get("resourcePackageName")), "value": val})

    if token_packs and tot_tok > 0:
        pct_left = round(rem_tok / tot_tok * 100, 1)
        bar = {"percent": pct_left, "tone": "green" if rem_tok / tot_tok >= 0.5 else ("amber" if rem_tok / tot_tok >= 0.2 else "red")}
        alert = {"kind": "percent", "value": pct_left, "threshold_key": "zhipu", "desc": "资源包剩余"}
        return quota_entry(
            p, "quota", "资源包剩余 tokens", _fmt_tokens(rem_tok),
            f"按量余额 {_fmt_money(balance, 'CNY')} · 按次资源包剩余 {int(rem_times)} 次", bar, details, alert=alert,
        )
    alert = {"kind": "balance", "currency": "CNY", "value": balance, "threshold_key": "zhipu_balance"}
    return quota_entry(
        p, "balance", "账户余额", _fmt_money(balance, "CNY"),
        f"按次资源包剩余 {int(rem_times)} 次" if times_packs else "按量计费", None, details, alert=alert,
    )


class UnsupportedQuota(Exception):
    pass


def quota_generic(p):
    """对自定义 / One-API / New-API 风格平台尝试通用余额接口探测。"""
    base = (p.get("base") or "").rstrip("/")
    if not base:
        raise UnsupportedQuota("该平台未提供余额查询接口")
    origin = base[:-3] if base.endswith("/v1") else base
    last_err = None
    not_found = False

    def try_get(url):
        try:
            return "ok", http_get_json(url, p["key"], timeout=8)
        except urllib.error.HTTPError as e:
            return "http", e
        except Exception as e:
            return "err", e

    urls = (origin + "/v1/user/balance", origin + "/user/balance")
    # 两个常见的余额接口路径并发尝试，取先成功者（按固定顺序判断结果）
    with ThreadPoolExecutor(max_workers=_fetch_pool_size(len(urls))) as ex:
        outcomes = [f.result() for f in [ex.submit(try_get, u) for u in urls]]
    for kind, val in outcomes:
        if kind == "http":
            if val.code in (404, 405):
                not_found = True
            else:
                last_err = val
            continue
        if kind == "err":
            last_err = val
            continue
        d = val
        if not isinstance(d, dict) or d.get("balance") is None or "error" in d:
            continue
        cur = d.get("unit") or d.get("currency") or "CNY"
        try:
            balance = float(d.get("balance"))
        except (TypeError, ValueError):
            continue
        details = []
        used = total = None
        try:
            me = http_get_json(origin + "/api/user/self", p["key"], timeout=8)
            md = me.get("data") if isinstance(me, dict) else None
            if isinstance(md, dict):
                uq, q = md.get("used_quota"), md.get("quota")
                if uq is not None or q is not None:
                    scale = 500000.0  # One-API / New-API 额度换算
                    used = float(uq or 0) / scale
                    total = (float(q or 0) + float(uq or 0)) / scale
                acct = md.get("display_name") or md.get("username")
                if acct:
                    details.append({"label": "账号", "value": str(acct)})
                if md.get("group"):
                    details.append({"label": "分组", "value": str(md["group"])})
        except Exception:
            pass
        parts = []
        if used is not None:
            parts.append(f"已用 {_fmt_money(used, cur)}")
        if total is not None:
            parts.append(f"总额 {_fmt_money(total, cur)}")
        if not parts:
            parts.append(f"计费币种 {cur}")
        if d.get("is_active") is False:
            parts.append("账户已停用")
        return quota_entry(p, "balance", "账户余额", _fmt_money(balance, cur), " · ".join(parts), None, details)
    if last_err is not None and not not_found:
        raise RuntimeError("余额接口请求失败: " + str(last_err)[:160])
    raise UnsupportedQuota("该平台未提供余额查询接口")


PROVIDER_PRESETS = {
    "": "自动识别 / 通用余额接口",
    "deepseek": "DeepSeek",
    "zhipu": "智谱",
    "radeon-cloud": "AMD GPU Cloud",
    "teamorouter": "TeamoRouter",
}
PRESET_DEFAULT_NAMES = {"deepseek": "DeepSeek", "zhipu": "智谱", "radeon-cloud": "AMD GPU Cloud"}
PRESET_DEFAULT_BASE = {"teamorouter": "https://api.teamorouter.com/v1"}


def discovered_providers():
    """从已缓存的网关模型列表中汇总服务商（模型 ID 形如 `服务商ID:模型`）。"""
    out = {}
    try:
        with db() as conn:
            rows = conn.execute(
                "select provider_id, model, owned_by from models order by model collate nocase"
            ).fetchall()
    except Exception:
        return out
    for r in rows:
        pid = r["provider_id"]
        if not pid:
            continue
        d = out.setdefault(pid, {"models": 0, "owned_by": [], "sample": []})
        d["models"] += 1
        ob = r["owned_by"]
        if ob and ob not in d["owned_by"]:
            d["owned_by"].append(ob)
        if len(d["sample"]) < 3:
            d["sample"].append(r["model"])
    return out


def _configured_provider_map(cfg=None):
    cfg = cfg or get_config()
    out = {}
    for item in cfg.get("providers") or []:
        if isinstance(item, dict) and item.get("id"):
            out[str(item["id"])] = item
    return out


def provider_display_name(pid, configured=None, owned_by=None):
    c = (configured or {}).get(pid) or {}
    if c.get("name"):
        return str(c["name"])
    if pid in PRESET_DEFAULT_NAMES:
        return PRESET_DEFAULT_NAMES[pid]
    if owned_by:
        return "/".join(owned_by[:2]) + " · " + pid[:8]
    return pid[:8] if len(pid) > 24 else pid


def read_enabled_providers():
    """网关发现的服务商 + 配置页填写的服务商信息（名称 / 类型 / 地址 / 密钥）。"""
    cfg = get_config()
    configured = _configured_provider_map(cfg)
    found = discovered_providers()
    out = []
    for pid in sorted(set(found) | set(configured)):
        c = configured.get(pid) or {}
        preset = str(c.get("preset") or (pid if pid in PRESET_DEFAULT_NAMES else ""))
        out.append({
            "id": pid,
            "preset": preset or pid,
            "name": provider_display_name(pid, configured, (found.get(pid) or {}).get("owned_by")),
            "key": (str(c.get("key") or "") or None),
            "base": str(c.get("base") or PRESET_DEFAULT_BASE.get(preset, "")),
        })
    out.sort(key=lambda p: p["name"].lower())
    return out


USAGE_DAYS = 7


def _day_str(ts=None):
    return time.strftime("%Y-%m-%d", time.localtime(ts if ts is not None else time.time()))


def _day_bounds(day):
    t = time.strptime(day, "%Y-%m-%d")
    start = int(time.mktime((t.tm_year, t.tm_mon, t.tm_mday, 0, 0, 0, 0, 0, -1)))
    return start, start + 86400


def _usage_upsert(provider_id, day, requests=None, tokens=None, cost=None, currency="", source=""):
    with db() as conn:
        conn.execute(
            """
            insert into usage_daily(provider_id, day, requests, tokens, cost, currency, source, updated_at)
            values(?,?,?,?,?,?,?,?)
            on conflict(provider_id, day) do update set
                requests=excluded.requests, tokens=excluded.tokens, cost=excluded.cost,
                currency=excluded.currency, source=excluded.source, updated_at=excluded.updated_at
            """,
            (provider_id, day, requests, tokens, cost, currency, source, int(time.time())),
        )


def collect_usage_teamorouter(p):
    """Teamrouter 支持按时间窗口查询：逐天回溯最近 7 天。"""
    base = (p.get("base") or "https://api.teamorouter.com/v1").rstrip("/")
    root = base[:-3] if base.endswith("/v1") else base
    now = int(time.time())
    days = [_day_str(now - i * 86400) for i in range(USAGE_DAYS)]

    def one(day):
        start, end = _day_bounds(day)
        end = min(end, now)
        u = http_get_json(f"{root}/v1/usage?start_time={start}&end_time={end}", p["key"])
        c = http_get_json(f"{root}/v1/billing/costs?start_time={start}&end_time={end}", p["key"])
        ca = c.get("total_amount") or {}
        return day, {
            "requests": int(c.get("requests", u.get("requests", 0)) or 0),
            "tokens": int((u.get("usage") or {}).get("total_tokens", 0) or 0),
            "cost": float(ca.get("value", 0) or 0),
            "currency": ca.get("currency", "USD"),
        }

    with ThreadPoolExecutor(max_workers=_fetch_pool_size(len(days))) as ex:
        results = list(ex.map(one, days))
    for day, r in results:
        _usage_upsert(p["id"], day, r["requests"], r["tokens"], r["cost"], r["currency"], "api")


def collect_usage_amd(p):
    """AMD 只给「今天」的数据：写入当天一行，之后每天自然累积。"""
    d = http_get_json("https://developer.amd.com.cn/radeon/api/v1/usage", p["key"])
    t = d.get("today") or {}
    day = str(d.get("tf_credits_day") or _day_str())[:10]
    _usage_upsert(
        p["id"], day,
        int(t.get("requests") or 0), int(t.get("total_tokens") or 0),
        float(t.get("cost") if t.get("cost") is not None else (d.get("daily_cost_used_usd") or 0)),
        "USD", "api",
    )


def record_balance(provider_id, balance, currency):
    """记录余额采样；没有用量接口的平台用相邻采样的下降量估算花费。"""
    now = int(time.time())
    with db() as conn:
        last = conn.execute(
            "select ts, balance from balance_samples where provider_id=? order by ts desc limit 1",
            (provider_id,),
        ).fetchone()
        if not last or abs(last["balance"] - balance) > 1e-9 or now - last["ts"] >= 3600:
            conn.execute(
                "insert into balance_samples(provider_id, ts, balance, currency) values(?,?,?,?)",
                (provider_id, now, float(balance), currency or ""),
            )
        conn.execute("delete from balance_samples where ts < ?", (now - 40 * 86400,))


def estimate_usage_from_balance(provider_id):
    """按天汇总余额下降量；上升（充值）的区间忽略，不编造。返回 {day: (cost, currency)}。"""
    with db() as conn:
        rows = conn.execute(
            "select ts, balance, currency from balance_samples where provider_id=? and ts >= ? order by ts",
            (provider_id, int(time.time()) - (USAGE_DAYS + 1) * 86400),
        ).fetchall()
    out = {}
    for prev, cur in zip(rows, rows[1:]):
        drop = prev["balance"] - cur["balance"]
        if drop > 1e-9:
            day = _day_str(cur["ts"])
            c, cu = out.get(day, (0.0, cur["currency"] or ""))
            out[day] = (c + drop, cu)
    return out


def collect_usage(providers, quota_items):
    """每轮配额刷新后调用：按平台能力采集用量；任一平台失败不影响其他平台。"""
    by_id = {q["provider_id"]: q for q in quota_items or []}

    def one(p):
        try:
            if not p.get("key"):
                return
            preset = p.get("preset") or p["id"]
            base = (p.get("base") or "").lower()
            if preset == "teamorouter" or "teamorouter.com" in base:
                collect_usage_teamorouter(p)
            elif preset == "radeon-cloud":
                collect_usage_amd(p)
            else:
                q = by_id.get(p["id"]) or {}
                al = q.get("alert") or {}
                if q.get("status") == "ok" and al.get("kind") == "balance":
                    record_balance(p["id"], al["value"], al.get("currency", ""))
                    for day, (cost, cur) in estimate_usage_from_balance(p["id"]).items():
                        _usage_upsert(p["id"], day, None, None, round(cost, 6), cur, "balance-diff")
        except Exception:
            pass

    with ThreadPoolExecutor(max_workers=_fetch_pool_size(max(1, len(providers)))) as ex:
        list(ex.map(one, providers))


def get_usage(provider_id):
    """返回最近 7 天（含今天）的逐日用量，缺失的天补 null，便于前端画断点。"""
    days = [_day_str(time.time() - i * 86400) for i in range(USAGE_DAYS - 1, -1, -1)]
    with db() as conn:
        rows = {
            r["day"]: r for r in conn.execute(
                "select * from usage_daily where provider_id=? and day>=?", (provider_id, days[0])
            )
        }
    series, sources, currency = [], set(), ""
    for d in days:
        r = rows.get(d)
        if r:
            sources.add(r["source"])
            currency = r["currency"] or currency
        series.append({
            "day": d,
            "requests": r["requests"] if r else None,
            "tokens": r["tokens"] if r else None,
            "cost": r["cost"] if r else None,
            "estimated": bool(r and r["source"] == "balance-diff"),
        })
    name = None
    for p in read_enabled_providers():
        if p["id"] == provider_id:
            name = p["name"]
    return {
        "provider_id": provider_id, "name": name, "currency": currency or "",
        "days": series,
        "metrics": [m for m in ("cost", "requests", "tokens") if any(x[m] is not None for x in series)],
        "estimated": "balance-diff" in sources,
        "has_data": any(x["cost"] is not None or x["requests"] is not None for x in series),
    }


def build_quotas():
    providers = read_enabled_providers()
    now = int(time.time())

    def fetch(p):
        try:
            preset = p.get("preset") or p["id"]
            base = (p.get("base") or "").lower()
            if not p.get("key"):
                r = quota_entry(p, "unknown", "剩余用量", "—", "未在配置页填写该服务商的密钥", status="unsupported")
            elif preset == "deepseek":
                r = quota_deepseek(p)
            elif preset == "zhipu":
                r = quota_zhipu(p)
            elif preset == "radeon-cloud":
                r = quota_amd(p)
            elif preset == "teamorouter" or "teamorouter.com" in base:
                r = quota_teamorouter(p)
            else:
                r = quota_generic(p)
        except UnsupportedQuota as e:
            r = quota_entry(p, "unknown", "剩余用量", "—", str(e) or "该平台未提供余额查询接口", status="unsupported")
        except Exception as e:
            r = quota_entry(p, "unknown", "剩余用量", "—", "获取失败", status="error", error=str(e)[:200])
        r["updated_at"] = now
        return r

    with ThreadPoolExecutor(max_workers=_fetch_pool_size(max(1, len(providers)))) as ex:
        return list(ex.map(fetch, providers))


def _quota_fingerprint():
    """已启用服务商（含名称/密钥尾号/接口地址）的指纹，用于发现服务商增删改。"""
    return tuple(sorted(
        (p["id"], p["name"], p.get("preset") or "", hashlib.sha256((p.get("key") or "").encode()).hexdigest()[:12], p.get("base") or "")
        for p in read_enabled_providers()
    ))


def refresh_quotas(force=False):
    with _quota_refresh_lock:
        if not force and time.time() - _quota_state["fetched_at"] < 5:
            return _quota_state["providers"]
        items = build_quotas()
        try:
            collect_usage(read_enabled_providers(), items)
        except Exception:
            pass
        fp = _quota_fingerprint()
        with _quota_lock:
            _quota_state["fetched_at"] = int(time.time())
            _quota_state["providers"] = items
            _quota_state["fingerprint"] = fp
        try:
            notify_quota_results(items)
        except Exception:
            pass
        return items


def get_quotas():
    ttl = int(get_config().get("quota_ttl_seconds") or 180)
    with _quota_lock:
        fetched = _quota_state["fetched_at"]
        items = list(_quota_state["providers"])
        old_fp = _quota_state.get("fingerprint")
    fp = _quota_fingerprint()
    changed = fp != old_fp
    stale = time.time() - fetched > ttl
    if (changed or stale) and not _quota_refresh_lock.locked():
        if fetched == 0 or changed:
            # 服务商列表/配置发生变化时同步刷新，刷新页面即可看到最新用量卡片
            refresh_quotas(force=True)
            with _quota_lock:
                fetched = _quota_state["fetched_at"]
                items = list(_quota_state["providers"])
        else:
            threading.Thread(target=refresh_quotas, daemon=True).start()
    return {"fetched_at": fetched, "ttl": ttl, "providers": items}


# ---------------------------------------------------------------------------
# Telegram 通知
# ---------------------------------------------------------------------------

def load_telegram_config(cfg=None):
    c = cfg or get_config()
    raw_ids = str(c.get("telegram_chat_ids") or "").replace("\n", ",")
    chat_ids = [x.strip() for x in raw_ids.split(",") if x.strip()]
    return {
        "enabled": bool(c.get("telegram_enabled")),
        "bot_token": str(c.get("telegram_bot_token") or "").strip(),
        "chat_ids": chat_ids,
        "notify_recovery": bool(c.get("telegram_notify_recovery", True)),
        "thresholds": {
            "deepseek": {"min": float(c.get("telegram_threshold_deepseek", 5.0))},
            "teamorouter": {"min": float(c.get("telegram_threshold_teamorouter", 2.0))},
            "amd": {"min": float(c.get("telegram_threshold_amd", 20.0))},
            "zhipu": {"min": float(c.get("telegram_threshold_zhipu", 10.0))},
            "zhipu_balance": {"min": float(c.get("telegram_threshold_zhipu_balance", 5.0))},
        },
    }


def _telegram_ready(cfg):
    return bool(cfg.get("enabled") and cfg.get("bot_token") and cfg.get("chat_ids"))


def _prune_old_probes():
    days = int(get_config().get("retention_days") or 0)
    if days <= 0:
        return 0
    cutoff = int(time.time()) - days * 86400
    with db() as conn:
        cur = conn.execute("delete from probes where ts < ?", (cutoff,))
        return cur.rowcount or 0


def _normalize_providers(raw):
    """校验配置页提交的服务商列表；密钥留空表示保持原值，clear_key 表示清除。"""
    if not isinstance(raw, list):
        raise ValueError("服务商配置需为列表")
    if len(raw) > 200:
        raise ValueError("服务商数量过多")
    old = _configured_provider_map()
    out, seen = [], set()
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError("服务商配置格式错误")
        pid = str(item.get("id") or "").strip()
        if not pid or len(pid) > 200:
            raise ValueError("服务商 ID 无效")
        if pid in seen:
            continue
        seen.add(pid)
        name = str(item.get("name") or "").strip()[:80]
        preset = str(item.get("preset") or "").strip()
        if preset not in PROVIDER_PRESETS:
            raise ValueError(f"服务商 {pid[:8]} 的类型无效")
        base = str(item.get("base") or "").strip().rstrip("/")
        if base and not re.match(r"^https?://[^\s]+$", base):
            raise ValueError(f"服务商 {name or pid[:8]} 的接口地址需以 http:// 或 https:// 开头")
        key = str(item.get("key") or "").strip()
        if len(key) > 500:
            raise ValueError("密钥过长")
        if item.get("clear_key"):
            key = ""
        elif not key:
            key = str((old.get(pid) or {}).get("key") or "")
        if not (name or preset or base or key):
            continue
        out.append({"id": pid, "name": name, "preset": preset, "base": base, "key": key})
    return out


def _apply_provider_names(providers):
    """把配置页的服务商名称同步到已缓存的模型记录，页面立即显示新名称。"""
    configured = {p["id"]: p for p in providers}
    found = discovered_providers()
    with db() as conn:
        for pid, d in found.items():
            conn.execute(
                "update models set provider=? where provider_id=?",
                (provider_display_name(pid, configured, d["owned_by"]), pid),
            )


def apply_config_updates(payload):
    """校验并保存配置页提交的 JSON，返回 (updates, errors)。"""
    if not isinstance(payload, dict):
        return {}, {"_": "请求体需为 JSON 对象"}
    updates, errors = {}, {}
    for key in CONFIG_SCHEMA:
        if key not in payload:
            continue
        try:
            updates[key] = _specify_value(key, payload[key])
        except ValueError as e:
            errors[key] = str(e)
    if payload.get("clear_telegram_bot_token"):
        updates["telegram_bot_token"] = ""
    else:
        token = payload.get("telegram_bot_token")
        if isinstance(token, str) and token.strip():
            updates["telegram_bot_token"] = token.strip()
    if payload.get("clear_gateway_api_key"):
        updates["gateway_api_key"] = ""
    else:
        gkey = payload.get("gateway_api_key")
        if isinstance(gkey, str) and gkey.strip():
            updates["gateway_api_key"] = gkey.strip()
    if "providers" in payload:
        try:
            updates["providers"] = _normalize_providers(payload["providers"])
        except ValueError as e:
            errors["providers"] = str(e)
    if errors:
        return {}, errors
    now = int(time.time())
    with db() as conn:
        for k, v in updates.items():
            conn.execute(
                "insert into settings(key, value, updated_at) values(?,?,?) "
                "on conflict(key) do update set value=excluded.value, updated_at=excluded.updated_at",
                (k, json.dumps(v, ensure_ascii=False), now),
            )
    invalidate_config_cache()
    if any(k in updates for k in ("gateway_base", "gateway_api_key", "providers")):
        with _quota_lock:
            _quota_state["fetched_at"] = 0
            _quota_state["fingerprint"] = None
        with _pricing_lock:
            _pricing_state["fetched_at"] = 0
    if "providers" in updates:
        _apply_provider_names(updates["providers"])
    _fetch_limiter.wake()
    if "retention_days" in updates:
        try:
            _prune_old_probes()
        except Exception:
            pass
    _scheduler_wake.set()
    if any(k in updates for k in ("gateway_base", "gateway_api_key", "providers")):
        # 网关/服务商变更后立即重新探测，否则首页会一直显示旧网关的报错直到下一轮定时探测
        threading.Thread(target=_probe_after_config, daemon=True).start()
    return updates, {}


def _probe_after_config():
    # 若上一轮（用旧配置）仍在跑，等它结束再用新配置跑一轮
    for _ in range(120):
        with _lock:
            busy = _state["probing"]
        if not busy:
            break
        time.sleep(1)
    run_probe("config")


def public_config(cfg=None):
    cfg = cfg or get_config()
    out = dict(cfg)
    out["telegram_bot_token"] = ""
    out["gateway_api_key"] = ""
    out["telegram_bot_token_set"] = bool(cfg.get("telegram_bot_token"))
    out["gateway_api_key_set"] = bool(cfg.get("gateway_api_key"))
    gateway_effective = get_gateway_base(cfg)
    try:
        gw_host = (urlparse(gateway_effective).hostname or "").lower()
    except Exception:
        gw_host = ""
    gateway_remote = gw_host not in ("", "127.0.0.1", "localhost", "::1", "host.docker.internal")
    configured = _configured_provider_map(cfg)
    found = discovered_providers()
    rows = []
    for pid in sorted(set(found) | set(configured), key=lambda x: provider_display_name(x, configured, (found.get(x) or {}).get("owned_by")).lower()):
        c = configured.get(pid) or {}
        d = found.get(pid) or {}
        rows.append({
            "id": pid,
            "name": c.get("name") or "",
            "display_name": provider_display_name(pid, configured, d.get("owned_by")),
            "preset": c.get("preset") or (pid if pid in PRESET_DEFAULT_NAMES else ""),
            "base": c.get("base") or "",
            "key_set": bool(c.get("key")),
            "models": d.get("models", 0),
            "owned_by": d.get("owned_by", []),
            "sample": d.get("sample", []),
            "discovered": pid in found,
        })
    out["providers"] = rows
    out["provider_presets"] = PROVIDER_PRESETS
    out["meta"] = {
        "gateway_effective": gateway_effective,
        "gateway_remote": gateway_remote,
        "gateway_key_available": bool(get_gateway_key(cfg)),
        "models_cached": sum(d["models"] for d in found.values()),
        "telegram_ready": _telegram_ready(load_telegram_config(cfg)),
        "telegram_config_file": str(TELEGRAM_CONFIG),
        "telegram_config_file_exists": TELEGRAM_CONFIG.exists(),
    }
    return out


def test_gateway_connection():
    cfg = get_config()
    gateway = get_gateway_base(cfg)
    key = get_gateway_key(cfg)
    if not key:
        return {"ok": False, "gateway": gateway, "error": "未填写网关密钥：请在下方「API 网关」中填写 Cherry Studio 的 API 网关密钥"}
    try:
        models = fetch_models(key, gateway)
        return {"ok": True, "gateway": gateway, "models": len(models)}
    except Exception as e:
        return {
            "ok": False,
            "gateway": gateway,
            "error": _gateway_error_message(cfg, gateway, e),
        }


def send_telegram_to(chat_id, text):
    cfg = load_telegram_config()
    if not (cfg.get("enabled") and cfg.get("bot_token")):
        return False
    try:
        data = json.dumps({"chat_id": str(chat_id), "text": text, "disable_web_page_preview": True}).encode()
        req = urllib.request.Request(
            "https://api.telegram.org/bot%s/sendMessage" % cfg["bot_token"],
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with _ext_opener.open(req, timeout=15) as r:
            resp = json.loads(r.read().decode("utf-8"))
            return bool(resp.get("ok"))
    except Exception:
        # 不记录异常详情，避免把含 token 的请求 URL 写进日志
        return False


def send_telegram(text):
    cfg = load_telegram_config()
    if not _telegram_ready(cfg):
        return False
    ok = False
    for cid in cfg.get("chat_ids") or []:
        ok = send_telegram_to(cid, text) or ok
    return ok


def _telegram_get(token, method, params=None, timeout=40):
    url = "https://api.telegram.org/bot%s/%s" % (token, method)
    if params:
        url += "?" + urlencode(params)
    req = urllib.request.Request(url, headers={"User-Agent": "CherryModelAvailability/1.0"})
    with _ext_opener.open(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def _notify_state(conn):
    return {
        r["key"]: (r["value"], r["updated_at"])
        for r in conn.execute("select key, value, updated_at from notify_state")
    }


def _notify_state_set(conn, key, value, ts):
    conn.execute(
        "insert into notify_state(key, value, updated_at) values(?,?,?) "
        "on conflict(key) do update set value=excluded.value, updated_at=excluded.updated_at",
        (key, value, ts),
    )


def _ts_str(ts=None):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts or time.time()))


def _parse_model_state(raw):
    """返回 (连续失败次数, 是否已进入通知集合, 连续成功次数)。兼容旧格式 ok / fail:...。"""
    if not raw:
        return 0, False, 0
    val = raw[0] if isinstance(raw, tuple) else raw
    if val == "ok":
        return 0, False, 0
    if val.startswith("fail:"):
        # 旧版本已记录过的失败：视为已通知过，避免升级后重复提醒
        return 1, True, 0
    try:
        d = json.loads(val)
        if isinstance(d, dict):
            return int(d.get("streak", 0)), bool(d.get("notified", False)), int(d.get("ok_streak", 0))
    except Exception:
        pass
    return 0, False, 0


MODEL_RECOVERY_CONFIRM = 2  # 连续成功次数达到该值才认定模型恢复


def notify_model_results(results):
    cfg = load_telegram_config()
    if not _telegram_ready(cfg) or not results:
        return
    fail_threshold = max(1, int(get_config().get("model_fail_threshold") or 2))
    recovery = bool(cfg.get("notify_recovery", True))
    now = int(time.time())

    def _gw_fail(r):
        return (not r["ok"]) and r["status"] == 0 and any(k in (r.get("error") or "") for k in GATEWAY_ERR_MARKERS)

    # 网关只负责发现模型列表；直连模型不受网关故障影响
    gw_models_failed = [r for r in results if _gw_fail(r)]
    gw_down = len(gw_models_failed) == len(results)  # 本轮每个模型都因网关失败
    with db() as conn:
        names = {
            r["model_id"]: (r["provider"], r["model"])
            for r in conn.execute("select model_id, provider, model from models")
        }
        state = _notify_state(conn)

    def label(mid):
        p, m = names.get(mid) or ("", mid)
        return f"{p} / {m}" if p else m

    prev_gw = state.get("gateway")
    gw_marked_down = bool(prev_gw and prev_gw[0] == "down")
    if gw_models_failed:
        if not gw_marked_down:
            with db() as conn:
                _notify_state_set(conn, "gateway", "down", now)
            if gw_down:
                send_telegram("⚠️ 模型监测异常\nAPI 网关不可达，本轮所有模型探测失败。\n时间：" + _ts_str(now))
            else:
                send_telegram(
                    "⚠️ API 网关不可达\n依赖网关的 %d 个模型无法探测；已配置密钥的模型仍在直连探测。\n时间：" % len(gw_models_failed)
                    + _ts_str(now)
                )
        if gw_down:
            return
        results = [r for r in results if not _gw_fail(r)]

    updates = []
    gateway_was_down = gw_marked_down and not gw_models_failed
    if gateway_was_down:
        updates.append(("gateway", "ok", now))

    result_by_id = {r["model_id"]: r for r in results}
    streaks, notified, ok_streaks = {}, {}, {}
    recoveries = []
    for r in results:
        mid = r["model_id"]
        streak, was_notified, ok_streak = _parse_model_state(state.get("model:" + mid))
        if r["ok"]:
            streak = 0
            if was_notified:
                ok_streak += 1
                # 连续成功达到确认次数才认为恢复，避免在失败/成功之间抖动导致反复通知
                if ok_streak >= MODEL_RECOVERY_CONFIRM:
                    if recovery:
                        recoveries.append(mid)
                    was_notified = False
                    ok_streak = 0
            else:
                ok_streak = 0
        else:
            streak = min(streak + 1, 99)
            ok_streak = 0
        streaks[mid] = streak
        notified[mid] = was_notified
        ok_streaks[mid] = ok_streak

    qualified = sorted(
        [mid for mid in result_by_id if (not result_by_id[mid]["ok"]) and streaks[mid] >= fail_threshold],
        key=label,
    )
    newly = [mid for mid in qualified if not notified[mid]]
    if newly:
        for mid in qualified:
            notified[mid] = True
    for mid in result_by_id:
        val = json.dumps(
            {"streak": streaks[mid], "notified": notified[mid], "ok_streak": ok_streaks[mid]},
            separators=(",", ":"),
        )
        updates.append(("model:" + mid, val, now))
    with db() as conn:
        for k, v, t in updates:
            _notify_state_set(conn, k, v, t)

    if gateway_was_down:
        send_telegram("✅ API 网关已恢复，模型探测恢复正常。\n时间：" + _ts_str(now))
    if newly:
        # 只提醒本次新达到连续失败阈值的模型；已通知过且尚未恢复的模型不重复提醒
        lines = [f"⚠️ {len(newly)} 个模型连续 {fail_threshold} 次探测失败"]
        for mid in newly:
            r = result_by_id[mid]
            err = (r.get("error") or "").strip()[:80]
            lines.append(f"• {label(mid)}（{r.get('status') or '无响应'}）" + (f"：{err}" if err else ""))
        still_down = len(qualified) - len(newly)
        if still_down > 0:
            lines.append(f"另有 {still_down} 个已通知模型仍未恢复")
        lines.append("时间：" + _ts_str(now))
        send_telegram("\n".join(lines))
    if recoveries:
        recoveries.sort(key=label)
        if len(recoveries) == 1:
            send_telegram(f"✅ 模型已恢复\n{label(recoveries[0])}\n时间：{_ts_str(now)}")
        else:
            lines = [f"✅ {len(recoveries)} 个模型已恢复"] + [f"• {label(m)}" for m in recoveries]
            lines.append("时间：" + _ts_str(now))
            send_telegram("\n".join(lines))


def notify_quota_results(items):
    cfg = load_telegram_config()
    if not _telegram_ready(cfg) or not items:
        return
    thresholds = cfg.get("thresholds") or {}
    recovery = bool(cfg.get("notify_recovery", True))
    now = int(time.time())
    with db() as conn:
        state = _notify_state(conn)
    updates, alerts, zero_alerts, recs = [], [], [], []
    for p in items:
        if p.get("status") != "ok":
            continue
        a = p.get("alert") or {}
        val = a.get("value")
        if val is None:
            continue
        thr = thresholds.get(a.get("threshold_key"))
        if not thr:
            continue
        try:
            minv = float(thr.get("min", 0))
            fval = float(val)
        except (TypeError, ValueError):
            continue
        key = "quota:" + p["provider_id"]
        prev = state.get(key)
        pv = prev[0] if prev else None
        # 兼容旧状态：alert:<ts> 等价于已经提醒过「余额不足」
        if pv and pv.startswith("alert:"):
            pv = "low"
        is_zero = fval <= 0
        is_low = fval < minv
        recovered_enough = fval >= minv * 1.05  # 回补 5% 缓冲，避免在阈值附近反复告警/恢复
        if is_zero:
            if pv != "zero":
                zero_alerts.append((p, a))
                updates.append((key, "zero", now))
        elif is_low:
            if pv != "low" and pv != "zero":
                alerts.append((p, a, minv))
                updates.append((key, "low", now))
            elif pv == "zero":
                updates.append((key, "low", now))
        else:
            if pv in ("low", "zero"):
                # 余额回到阈值以上且带有 5% 缓冲，才认定为恢复
                if recovered_enough:
                    if recovery:
                        recs.append((p, a))
                    updates.append((key, "ok", now))
            elif pv != "ok":
                updates.append((key, "ok", now))
    with db() as conn:
        for k, v, t in updates:
            _notify_state_set(conn, k, v, t)

    def item_line(p, a):
        if a.get("kind") == "balance":
            return f"• {p['name']}：账户余额 {_fmt_money(a.get('value', 0), a.get('currency'))}"
        return f"• {p['name']}：{a.get('desc') or '剩余额度'} {a.get('value')}%"

    if len(alerts) == 1:
        p, a, minv = alerts[0]
        if a.get("kind") == "balance":
            cur = a.get("currency")
            send_telegram(
                f"💸 账户余额不足\n平台：{p['name']}\n"
                f"当前余额：{_fmt_money(a.get('value', 0), cur)}\n"
                f"预警阈值：{_fmt_money(minv, cur)}\n时间：{_ts_str(now)}"
            )
        else:
            desc = a.get("desc") or "剩余额度"
            send_telegram(
                f"💸 平台额度不足\n平台：{p['name']}\n"
                f"{desc}：{a.get('value')}%\n"
                f"预警阈值：{minv:g}%\n时间：{_ts_str(now)}"
            )
    elif alerts:
        lines = [f"💸 {len(alerts)} 个平台余额/额度不足"]
        for p, a, minv in alerts:
            unit = _fmt_money(minv, a.get("currency")) if a.get("kind") == "balance" else f"{minv:g}%"
            lines.append(item_line(p, a) + f"（阈值 {unit}）")
        lines.append("时间：" + _ts_str(now))
        send_telegram("\n".join(lines))

    if len(zero_alerts) == 1:
        p, a = zero_alerts[0]
        if a.get("kind") == "balance":
            send_telegram(
                f"🚨 账户余额已耗尽\n平台：{p['name']}\n"
                f"当前余额：{_fmt_money(0, a.get('currency'))}\n时间：{_ts_str(now)}"
            )
        else:
            send_telegram(
                f"🚨 平台额度已用尽\n平台：{p['name']}\n"
                f"{a.get('desc') or '剩余额度'}：0%\n时间：{_ts_str(now)}"
            )
    elif zero_alerts:
        lines = [f"🚨 {len(zero_alerts)} 个平台余额/额度已耗尽"]
        lines += [item_line(p, a) for p, a in zero_alerts]
        lines.append("时间：" + _ts_str(now))
        send_telegram("\n".join(lines))

    if len(recs) == 1:
        p, a = recs[0]
        if a.get("kind") == "balance":
            send_telegram(
                f"✅ 账户余额已恢复\n平台：{p['name']}\n"
                f"当前余额：{_fmt_money(a.get('value', 0), a.get('currency'))}\n时间：{_ts_str(now)}"
            )
        else:
            send_telegram(
                f"✅ 平台额度已恢复\n平台：{p['name']}\n"
                f"{a.get('desc') or '剩余额度'}：{a.get('value')}%\n时间：{_ts_str(now)}"
            )
    elif recs:
        lines = [f"✅ {len(recs)} 个平台余额/额度已恢复"]
        lines += [item_line(p, a) for p, a in recs]
        lines.append("时间：" + _ts_str(now))
        send_telegram("\n".join(lines))


# ---------------------------------------------------------------------------
# Telegram Bot 查询命令
# ---------------------------------------------------------------------------

def _fmt_price_num(v):
    try:
        x = float(v)
    except (TypeError, ValueError):
        return "—"
    if x == 0:
        return "0"
    return (f"{x:.6f}" if abs(x) < 1 else f"{x:.4f}").rstrip("0").rstrip(".")


def _fmt_price_line(price):
    if not price:
        return "价格：暂无数据"
    cur = (price.get("currency") or "").upper()
    sym = {"CNY": "¥", "RMB": "¥", "USD": "$"}.get(cur, (cur + " ") if cur else "")
    parts = [
        f"输入 {sym}{_fmt_price_num(price.get('input'))}",
        f"输出 {sym}{_fmt_price_num(price.get('output'))}",
    ]
    if price.get("cache_read") is not None:
        parts.append(f"缓存命中 {sym}{_fmt_price_num(price.get('cache_read'))}")
    line = "价格(每百万 tokens)：" + " / ".join(parts)
    extras = []
    if price.get("list_input") is not None and price.get("list_output") is not None:
        extras.append(f"官方标价 {sym}{_fmt_price_num(price['list_input'])}/{sym}{_fmt_price_num(price['list_output'])}")
    op = price.get("off_peak")
    if op:
        s = f"空闲 {sym}{_fmt_price_num(op.get('input'))}/{sym}{_fmt_price_num(op.get('output'))}"
        if op.get("cache_read") is not None:
            s += f"/{sym}{_fmt_price_num(op.get('cache_read'))}"
        extras.append(s)
    if price.get("note"):
        extras.append(price["note"])
    if extras:
        line += "（" + " · ".join(extras) + "）"
    return line


def _db_models():
    with db() as conn:
        return [
            dict(r)
            for r in conn.execute(
                "select model_id, provider, model from models order by provider collate nocase, model collate nocase"
            )
        ]


def _model_availability(model_id, now):
    with db() as conn:
        latest = conn.execute(
            "select ts, status, ok, latency_ms, error from probes where model_id=? order by id desc limit 1",
            (model_id,),
        ).fetchone()
        agg = conn.execute(
            "select count(*) n, coalesce(sum(ok), 0) ok from probes where model_id=? and ts>=?",
            (model_id, now - 24 * 3600),
        ).fetchone()
    return (dict(latest) if latest else None), dict(agg)


def _model_status_brief(model_id, now):
    latest, _ = _model_availability(model_id, now)
    if not latest:
        return "❔ 无数据"
    if latest["ok"]:
        return "✅ 可用"
    code = latest["status"] or ""
    return "❌ 不可用" + (f"（{code}）" if code else "")


def _search_models(keyword):
    kw = (keyword or "").strip().lower()
    rows = _db_models()
    if not kw:
        return rows
    return [
        m for m in rows
        if kw in (m.get("model") or "").lower()
        or kw in (m.get("provider") or "").lower()
        or kw in (m.get("model_id") or "").lower()
    ]


def _pricing_by_model_id():
    pricing = build_pricing_data()
    pmap = {}
    for prov in pricing.get("providers", []):
        for mm in prov.get("monitored", []):
            pmap[mm.get("model_id")] = mm.get("price")
    return pmap


def telegram_command_reply(text):
    parts = (text or "").strip().split(None, 1)
    if not parts:
        return ""
    cmd = parts[0].split("@")[0].lower()
    arg = parts[1].strip() if len(parts) > 1 else ""
    now = int(time.time())
    if cmd in ("/start", "/help", "/h"):
        return (
            "查询命令（简洁 / 完整均可）：\n"
            "/m 或 /model 关键词 — 查可用性 + 价格（例：/m gemini）\n"
            "/p 或 /price 关键词 — 只查价格（例：/p deepseek）\n"
            "/l 或 /list — 列出全部模型\n"
            "/h 或 /help — 查看本帮助"
        )
    if cmd in ("/l", "/list"):
        rows = _db_models()
        if not rows:
            return "暂无监控模型"
        return "\n".join(
            f"{_model_status_brief(m['model_id'], now)}  {m['provider']} / {m['model']}"
            for m in rows
        )
    if cmd in ("/m", "/model", "/p", "/price"):
        price_only = cmd in ("/p", "/price")
        if not arg:
            usage = "/p 关键词" if price_only else "/m 关键词"
            return f"用法：{usage}，例如 {usage.replace('关键词', 'gemini')}"
        matches = _search_models(arg)
        if not matches:
            return f"未找到匹配「{arg}」的模型，发送 /l 查看全部模型"
        limit = 12
        shown = matches[:limit]
        blocks = []
        pmap = _pricing_by_model_id()
        for m in shown:
            lines = [f"{m['provider']} / {m['model']}"]
            if not price_only:
                latest, agg = _model_availability(m["model_id"], now)
                if latest:
                    state = "✅ 可用" if latest["ok"] else "❌ 不可用"
                    lat = latest.get("latency_ms") or 0
                    lat_s = f"{lat / 1000:.1f}s" if lat >= 1000 else f"{lat}ms"
                    n = agg["n"] or 0
                    up = f"{agg['ok']}/{n}（{round(agg['ok'] / n * 100)}%）" if n else "—"
                    line = f"{state} · 延迟 {lat_s} · 24h 可用率 {up}"
                    if not latest["ok"] and latest.get("error"):
                        line += f" · {str(latest['error'])[:60]}"
                    lines.append(line)
                else:
                    lines.append("暂无探测数据")
            lines.append(_fmt_price_line(pmap.get(m["model_id"])))
            blocks.append("\n".join(lines))
        reply = "\n\n".join(blocks)
        if len(matches) > limit:
            reply += f"\n\n…还有 {len(matches) - limit} 个匹配，请输入更精确的关键词"
        return reply
    return "未知命令，发送 /help 查看用法"


def telegram_bot_loop():
    """常驻轮询线程：配置页保存/修改/关闭 Telegram 后自动生效，无需重启。"""
    sig = None
    offset = None
    while True:
        cfg = load_telegram_config()
        if not _telegram_ready(cfg):
            sig = None
            offset = None
            time.sleep(5)
            continue
        token = cfg["bot_token"]
        allowed = {str(c) for c in (cfg.get("chat_ids") or [])}
        cur_sig = (token, tuple(sorted(allowed)))
        if cur_sig != sig:
            sig = cur_sig
            offset = None
            # 丢弃历史积压消息，避免回复很久以前的消息
            try:
                data = _telegram_get(token, "getUpdates", {"timeout": 0, "limit": 100}, timeout=15)
                for u in data.get("result", []):
                    offset = max(offset or 0, int(u.get("update_id", 0)) + 1)
            except Exception:
                pass
        try:
            params = {"timeout": 25, "allowed_updates": json.dumps(["message"])}
            if offset is not None:
                params["offset"] = offset
            data = _telegram_get(token, "getUpdates", params, timeout=45)
            for u in data.get("result", []):
                offset = max(offset or 0, int(u.get("update_id", 0)) + 1)
                msg = u.get("message") or {}
                chat_id = str((msg.get("chat") or {}).get("id") or "")
                text = (msg.get("text") or "").strip()
                if not chat_id or not text or chat_id not in allowed:
                    continue
                if not text.startswith("/"):
                    continue
                try:
                    reply = telegram_command_reply(text)
                except Exception as e:
                    reply = "查询出错：" + str(e)[:100]
                if reply:
                    send_telegram_to(chat_id, reply)
        except Exception:
            time.sleep(5)


def _direct_target(model_id, configured):
    """按模型 ID 前缀找到服务商自己的 base + key；任一缺失返回 None（回退到网关）。"""
    pid, sep, name = model_id.partition(":")
    if not sep or not name:
        return None
    c = configured.get(pid) or {}
    preset = str(c.get("preset") or (pid if pid in PRESET_DEFAULT_NAMES else ""))
    base = str(c.get("base") or PRESET_DEFAULT_BASE.get(preset, "")).strip().rstrip("/")
    key = str(c.get("key") or "").strip()
    if not base or not key:
        return None
    return base, key, name


def _error_text(e):
    body = e.read().decode("utf-8", "replace")
    try:
        j = json.loads(body)
        err = j.get("error")
        msg = err.get("message") if isinstance(err, dict) else (err if isinstance(err, str) else None)
        return (msg or j.get("message") or body).strip()[:240] if isinstance(j, dict) else body.strip()[:240]
    except Exception:
        return body.strip()[:240]


def probe_one(key, model_id, gateway=None, timeout=None, direct=None):
    """探测单个模型。direct=(base, key, 真实模型名) 时直连服务商，否则经网关。"""
    t0 = time.time()
    cfg = get_config()
    timeout = float(timeout or cfg.get("probe_timeout_seconds") or 45)
    if direct:
        base, dkey, real_model = direct
        route = "direct"
    else:
        base, dkey, real_model = (gateway or get_gateway_base(cfg)).rstrip("/"), key, model_id
        route = "gateway"
    payload = {
        "model": real_model,
        "messages": [{"role": "user", "content": "ping"}],
        "max_tokens": 1,
        "stream": False,
    }
    req = urllib.request.Request(
        base + "/chat/completions",
        data=json.dumps(payload).encode(),
        headers={"Authorization": "Bearer " + (dkey or ""), "Content-Type": "application/json",
                 "User-Agent": "ModelAvailability/1.0"},
        method="POST",
    )
    # 直连外部服务商走外部 opener（遵循代理等设置）；网关走原来的 opener
    opener = _ext_opener if direct else _opener
    status, ok, err = 0, 0, ""
    try:
        with opener.open(req, timeout=timeout) as r:
            r.read()
            status = r.status
            ok = 1 if 200 <= status < 300 else 0
    except urllib.error.HTTPError as e:
        status = e.code
        err = _error_text(e)
    except Exception as e:
        status, err = 0, str(e)[:240]
    return {
        "model_id": model_id,
        "status": status,
        "ok": ok,
        "latency_ms": int((time.time() - t0) * 1000),
        "error": err,
        "route": route,
    }


def run_probe(reason="scheduled"):
    """执行一轮完整探测；若上一轮还没结束则直接返回 False。"""
    with _lock:
        if _state["probing"]:
            return False
        _state["probing"] = True
    try:
        cfg = get_config()
        gateway = get_gateway_base(cfg)
        key = get_gateway_key(cfg)
        configured = _configured_provider_map(cfg)
        workers = max(1, min(32, int(cfg.get("probe_workers") or 6)))
        timeout = float(cfg.get("probe_timeout_seconds") or 45)
        retention_days = int(cfg.get("retention_days") or 0)
        listed = None
        gw_err = None
        try:
            listed = fetch_models(key, gateway)
        except Exception as e:
            msg = _gateway_error_message(cfg, gateway, e)
            gw_err = msg if msg.startswith(GATEWAY_ERR_PREFIX) else "API 网关不可达: " + msg

        with db() as conn:
            if listed is not None:
                seen = set()
                for m in listed:
                    mid = m.get("id")
                    if not mid:
                        continue
                    seen.add(mid)
                    pid, _, mname = mid.partition(":")
                    pname = provider_display_name(pid, configured, [m.get("owned_by")] if m.get("owned_by") else None)
                    conn.execute(
                        """
                        insert into models(model_id, provider_id, provider, model, owned_by, first_seen, last_seen)
                        values(?,?,?,?,?,?,?)
                        on conflict(model_id) do update set
                            provider=excluded.provider, model=excluded.model,
                            owned_by=excluded.owned_by, last_seen=excluded.last_seen
                        """,
                        (mid, pid, pname, mname or mid, m.get("owned_by") or "", int(time.time()), int(time.time())),
                    )
                model_ids = list(seen)
                # 网关成功返回模型列表时，清理已从网关消失（删除/停用）的模型，
                # 避免它们继续出现在状态表、小时矩阵和时间线上
                if seen:
                    marks = ",".join("?" for _ in seen)
                    stale = [
                        r["model_id"]
                        for r in conn.execute(
                            "select model_id from models where model_id not in (%s)" % marks,
                            tuple(seen),
                        )
                    ]
                    if stale:
                        conn.executemany("delete from models where model_id = ?", [(s,) for s in stale])
                        conn.executemany(
                            "delete from notify_state where key = ?",
                            [("model:" + s,) for s in stale],
                        )
            else:
                # 网关离线：沿用已缓存的模型列表
                model_ids = [
                    r["model_id"]
                    for r in conn.execute(
                        "select model_id from models order by provider collate nocase, model collate nocase"
                    )
                ]

        # 能直连的模型（服务商配置了 base 和 key）不经网关；其余仍走网关
        targets = {mid: _direct_target(mid, configured) for mid in model_ids}
        results = []
        gw_models = [mid for mid, t in targets.items() if not t]
        if gw_err is not None:
            # 网关不可达：直连模型照常探测；只有依赖网关的模型才记为网关故障
            for mid in gw_models:
                results.append({"model_id": mid, "status": 0, "ok": 0, "latency_ms": 0, "error": gw_err, "route": "gateway"})
            run_ids = [mid for mid in model_ids if targets[mid]]
        else:
            run_ids = list(model_ids)
        if run_ids:
            with ThreadPoolExecutor(max_workers=workers) as ex:
                futs = [ex.submit(probe_one, key, mid, gateway, timeout, targets[mid]) for mid in run_ids]
                for f in as_completed(futs):
                    results.append(f.result())

        ts = int(time.time())
        with db() as conn:
            conn.executemany(
                "insert into probes(ts, model_id, status, ok, latency_ms, error, route) values(?,?,?,?,?,?,?)",
                [
                    (ts, r["model_id"], r["status"], r["ok"], r["latency_ms"], r["error"], r.get("route") or "")
                    for r in results
                ],
            )
            if retention_days > 0:
                conn.execute("delete from probes where ts < ?", (ts - retention_days * 86400,))
        with _lock:
            _state.update(gateway_ok=gw_err is None, last_probe=ts, last_error=gw_err,
                          direct_models=sum(1 for t in targets.values() if t), total_models=len(targets))
        try:
            notify_model_results(results)
        except Exception:
            pass
        return True
    finally:
        with _lock:
            _state["probing"] = False


def scheduler():
    time.sleep(0.5)
    threading.Thread(target=refresh_quotas, daemon=True).start()
    threading.Thread(target=refresh_pricing, daemon=True).start()
    threading.Thread(target=telegram_bot_loop, daemon=True).start()
    run_probe("startup")
    while True:
        interval = max(30, int(get_config().get("probe_interval_seconds") or 600))
        if _scheduler_wake.wait(interval):
            # 配置页保存后重新计时，使新的刷新周期立即按新间隔生效
            _scheduler_wake.clear()
            continue
        threading.Thread(target=refresh_quotas, daemon=True).start()
        threading.Thread(target=refresh_pricing, daemon=True).start()
        run_probe("scheduled")


def _choose_bucket(hours):
    if hours <= 6:
        return 300
    if hours <= 24:
        return 600
    if hours <= 72:
        return 1800
    if hours <= 24 * 8:
        return 3600
    return 7200


def _safe_hours(raw):
    try:
        hours = int(raw)
    except (TypeError, ValueError):
        hours = 24
    return max(1, min(hours, 24 * 30))


def load_pricing():
    try:
        with open(PRICING_FILE, encoding="utf-8") as f:
            return (json.load(f) or {}).get("models", {}) or {}
    except Exception:
        return {}


RECOMMEND_SCENARIOS = [
    ("fast", "快速", "响应快、便宜、稳定，适合日常轻量任务", {"speed": 0.45, "uptime": 0.30, "cheap": 0.20, "capability": 0.05}),
    ("general", "通用", "速度、价格与能力均衡的日常主力", {"speed": 0.25, "uptime": 0.30, "cheap": 0.20, "capability": 0.25}),
    ("hard", "攻坚", "优先按真实能力分排序，兼顾可用性，适合复杂推理与高难任务", {"speed": 0.10, "uptime": 0.20, "cheap": 0.05, "capability": 0.65}),
]


def load_capability():
    try:
        with open(CAPABILITY_FILE, encoding="utf-8") as f:
            data = json.load(f) or {}
        return {str(k).lower(): v for k, v in (data.get("models") or {}).items()}
    except Exception:
        return {}


def build_recommendations(models, latest, rows24, now):
    """基于近 24h 可用率、探测延迟中位数、价格与能力分（AA Intelligence Index）评分。"""
    pricing = load_pricing()
    caps = load_capability()
    ok_count, total, lats = {}, {}, {}
    for r in rows24:
        mid = r["model_id"]
        total[mid] = total.get(mid, 0) + 1
        if r["ok"]:
            ok_count[mid] = ok_count.get(mid, 0) + 1
            try:
                lats.setdefault(mid, []).append(float(r["latency_ms"] or 0))
            except (TypeError, ValueError):
                pass

    candidates = []
    for m in models:
        mid = m["model_id"]
        l = latest.get(mid)
        if not l or not l.get("ok"):
            continue
        n = total.get(mid, 0)
        uptime = (ok_count.get(mid, 0) / n) if n else 0.0
        vals = lats.get(mid) or []
        med = statistics.median(vals) if vals else float(l.get("latency_ms") or 0)
        pr = pricing.get(mid) or {}
        known = ("input" in pr and "output" in pr)
        pin = float(pr.get("input", 0.0)) if known else 0.0
        pout = float(pr.get("output", 0.0)) if known else 0.0
        blended = (pin + pout) / 2.0
        speed = 1.0 / (1.0 + med / 1200.0)
        cheap = (1.0 / (1.0 + blended / 1.0)) if known else 0.35
        cap_raw = caps.get((m.get("model") or "").lower())
        try:
            cap_score = float(cap_raw) if cap_raw is not None else None
        except (TypeError, ValueError):
            cap_score = None
        cap_norm = (cap_score / 100.0) if cap_score is not None else 0.20
        candidates.append({
            "model_id": mid,
            "provider": m.get("provider") or "",
            "model": m.get("model") or mid,
            "latency_ms": int(round(med)),
            "uptime": round(uptime, 3),
            "ok_count": ok_count.get(mid, 0),
            "samples": n,
            "price_input": pin,
            "price_output": pout,
            "price_note": pr.get("note") or ("" if known else "暂无价格"),
            "capability": round(cap_score, 1) if cap_score is not None else None,
            "capability_source": "Artificial Analysis Intelligence Index" if cap_score is not None else "未收录（按 20 分兜底）",
            "_speed": speed,
            "_cheap": cheap,
            "_cap": cap_norm,
        })

    scenarios = []
    used_picks = set()
    for sid, label, desc, w in RECOMMEND_SCENARIOS:
        pool = [c for c in candidates if c["model_id"] not in used_picks] or candidates
        ranked = []
        for c in pool:
            score = (
                w["speed"] * c["_speed"] + w["uptime"] * c["uptime"]
                + w["cheap"] * c["_cheap"] + w["capability"] * c["_cap"]
            )
            item = {k: v for k, v in c.items() if not k.startswith("_")}
            item["score"] = round(score, 4)
            ranked.append((score, c["_cap"], c["uptime"], -c["latency_ms"], item))
        ranked.sort(key=lambda x: (x[0], x[1], x[2], x[3]), reverse=True)
        items = [x[4] for x in ranked[:3]]
        if items:
            used_picks.add(items[0]["model_id"])
        scenarios.append({
            "id": sid,
            "label": label,
            "desc": desc,
            "pick": items[0] if items else None,
            "alternatives": items[1:] if len(items) > 1 else [],
        })
    return {"computed_at": now, "window_hours": 24, "scenarios": scenarios}


# ---------------------------------------------------------------------------
# 模型价格拉取（官方价格接口 / 官方定价文档）
# ---------------------------------------------------------------------------

def fetch_teamorouter_prices():
    d = http_get_json("https://api.teamorouter.com/v1/models/pricing", None, timeout=15)
    out = {}
    for m in d.get("models") or []:
        mid = m.get("id")
        if not mid:
            continue
        cost = m.get("cost")
        if not isinstance(cost, dict) or cost.get("input") is None:
            rq = (m.get("route_quotes") or {}).get("low_price") or {}
            cost = rq.get("cost") or {}
        if not isinstance(cost, dict) or cost.get("input") is None:
            continue
        lc = m.get("list_cost") or {}
        entry = {
            "input": cost.get("input"),
            "output": cost.get("output"),
            "cache_read": cost.get("cached_input", cost.get("cache_read")),
            "list_input": lc.get("input"),
            "list_output": lc.get("output"),
            "currency": lc.get("currency") or "USD",
            "display_name": m.get("display_name") or mid,
        }
        if "free" in mid.lower():
            entry["note"] = "福利免费版（按极低价格计费）"
        out[mid] = entry
    if not out:
        raise RuntimeError("价格接口未返回模型价格")
    return out


def fetch_deepseek_prices():
    text = http_get_text("https://api-docs.deepseek.com/zh-cn/quick_start/pricing.md")
    lines = text.splitlines()
    cols = None
    for line in lines:
        if line.startswith("|") and "deepseek-flash" in line and "deepseek-v4-pro" in line:
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            cols = []
            for c in cells:
                mm = re.match(r"^(deepseek-[\w.-]+)", c.replace(" ", ""))
                cols.append(mm.group(1) if mm else None)
            break
    if not cols:
        raise RuntimeError("未在定价文档中找到模型表头")
    nmodels = sum(1 for c in cols if c)
    data = {}
    for line in lines:
        if not line.startswith("|"):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) < len(cols):
            continue
        label = " ".join(cells[:-nmodels])
        if "百万tokens" not in label:
            continue
        if "缓存命中" in label and "未命中" not in label:
            kind = "cache_read"
        elif "缓存未命中" in label:
            kind = "input"
        elif "输出" in label:
            kind = "output"
        else:
            continue
        if "高峰" in label:
            slot = "peak"
        elif "空闲" in label:
            slot = "off_peak"
        else:
            continue
        for i, mid in enumerate(cols):
            if not mid:
                continue
            di = len(cells) - nmodels + (i - (len(cols) - nmodels))
            if di < 0 or di >= len(cells):
                continue
            val = _num(cells[di])
            if val is None:
                continue
            data.setdefault(mid, {}).setdefault(slot, {})[kind] = val
    out = {}
    for mid, dd in data.items():
        peak = dd.get("peak") or {}
        off = dd.get("off_peak") or {}
        if peak.get("input") is None or peak.get("output") is None:
            continue
        entry = {
            "input": peak.get("input"),
            "output": peak.get("output"),
            "cache_read": peak.get("cache_read"),
            "currency": "CNY",
            "note": "高峰时段价；空闲时段为半价（北京时间工作日 9:00-12:00、14:00-18:00 为高峰）",
        }
        if off:
            entry["off_peak"] = {
                "input": off.get("input"),
                "output": off.get("output"),
                "cache_read": off.get("cache_read"),
            }
        out[mid] = entry
    if not out:
        raise RuntimeError("解析 DeepSeek 价格失败")
    return out


def fetch_zhipu_prices():
    text = http_get_text("https://docs.bigmodel.cn/cn/guide/start/pricing.md")
    out = {}
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("|") or line.startswith(">"):
            continue
        cells = [c.strip() for c in line.strip("|").split("|")]
        if len(cells) < 6:
            continue
        name = cells[0]
        if not re.match(r"^GLM-[0-9]", name):
            continue
        if "输入长度" in cells[1] or cells[1] == "上下文":
            continue
        inp, outp, cache = _num(cells[2]), _num(cells[3]), _num(cells[5])
        if inp is None or outp is None:
            continue
        mid = name.lower()
        if mid in out:
            continue
        out[mid] = {
            "input": inp,
            "output": outp,
            "cache_read": cache,
            "currency": "CNY",
            "note": "元/百万 Tokens（官方定价文档）",
        }
    if not out:
        raise RuntimeError("解析智谱价格失败")
    return out


def fetch_amd_prices():
    key = None
    for p in read_enabled_providers():
        if p.get("id") == "radeon-cloud" or p.get("preset") == "radeon-cloud":
            key = p.get("key")
            break
    if not key:
        raise RuntimeError("未找到 AMD GPU Cloud API Key")
    d = http_get_json("https://developer.amd.com.cn/radeon/api/v1/models", key, timeout=15)
    rows = d.get("data") or d.get("models") or []
    out = {}
    for m in rows:
        mid = m.get("id")
        if not mid:
            continue
        pr = m.get("pricing") or {}
        if not pr:
            provs = m.get("providers") or []
            if provs:
                pr = provs[0].get("pricing") or {}
        if not pr:
            continue
        try:
            inp = float(pr.get("prompt")) * 1e6
            outp = float(pr.get("completion")) * 1e6
        except (TypeError, ValueError):
            continue
        cache = None
        try:
            if pr.get("input_cache_read") is not None:
                cache = float(pr.get("input_cache_read")) * 1e6
        except (TypeError, ValueError):
            pass
        out[mid] = {
            "input": round(inp, 6),
            "output": round(outp, 6),
            "cache_read": round(cache, 6) if cache is not None else None,
            "currency": "USD",
            "note": "免费" if m.get("free") else "按量计费 · 每日 $5 额度上限",
        }
    if not out:
        raise RuntimeError("解析 AMD 模型价格失败")
    return out


PRICING_SOURCES = [
    ("teamorouter", "TeamoRouter", fetch_teamorouter_prices,
     "https://api.teamorouter.com/v1/models/pricing", "https://teamorouter.com/models"),
    ("deepseek", "DeepSeek", fetch_deepseek_prices,
     "https://api-docs.deepseek.com/zh-cn/quick_start/pricing", "https://api-docs.deepseek.com/zh-cn/quick_start/pricing/"),
    ("zhipu", "智谱 ZhiPu", fetch_zhipu_prices,
     "https://docs.bigmodel.cn/cn/guide/start/pricing", "https://open.bigmodel.cn/pricing"),
    ("radeon-cloud", "AMD GPU Cloud", fetch_amd_prices,
     "https://developer.amd.com.cn/radeon/api/v1/models", "https://developer.amd.com.cn/radeon/tokenfactory"),
]


def fetch_all_prices():
    now = int(time.time())

    def run(spec):
        sid, name, fn, source_url, page_url = spec
        base = {
            "id": sid, "name": name, "source_url": source_url, "page_url": page_url,
            "fetched_at": now, "models": {},
        }
        try:
            models = fn()
            base.update(status="ok", error="", models=models)
        except Exception as e:
            base.update(status="error", error=str(e)[:200])
        return base

    with ThreadPoolExecutor(max_workers=_fetch_pool_size(len(PRICING_SOURCES))) as ex:
        return list(ex.map(run, PRICING_SOURCES))


def refresh_pricing(force=False):
    with _pricing_refresh_lock:
        if not force and time.time() - _pricing_state["fetched_at"] < 5:
            return _pricing_state
        providers = fetch_all_prices()
        with _pricing_lock:
            _pricing_state["fetched_at"] = int(time.time())
            _pricing_state["providers"] = providers
        return {"fetched_at": _pricing_state["fetched_at"], "providers": providers}


def get_pricing():
    ttl = int(get_config().get("pricing_ttl_seconds") or 600)
    with _pricing_lock:
        fetched = _pricing_state["fetched_at"]
        providers = list(_pricing_state["providers"])
    if time.time() - fetched > ttl and not _pricing_refresh_lock.locked():
        if fetched == 0:
            refresh_pricing()
        else:
            threading.Thread(target=refresh_pricing, daemon=True).start()
        with _pricing_lock:
            fetched = _pricing_state["fetched_at"]
            providers = list(_pricing_state["providers"])
    return {"fetched_at": fetched, "ttl": ttl, "providers": providers}


def build_pricing_data():
    snap = get_pricing()
    providers = snap["providers"]
    by_id = {}
    for prov in providers:
        for mid, p in (prov.get("models") or {}).items():
            by_id.setdefault(prov["id"], {})[mid] = p
    with db() as conn:
        models = [dict(r) for r in conn.execute(
            "select * from models order by provider collate nocase, model collate nocase"
        )]
    grouped = {prov["id"]: [] for prov in providers}
    for m in models:
        pid = m.get("provider_id") or ""
        pname = m.get("provider") or ""
        mname = m.get("model") or m.get("model_id") or ""
        src = None
        if pid in grouped:
            src = pid
        elif "teamorouter" in pname.lower() or mname in by_id.get("teamorouter", {}):
            src = "teamorouter"
        elif "deepseek" in pname.lower():
            src = "deepseek"
        elif "zhipu" in pname.lower():
            src = "zhipu"
        elif "amd" in pname.lower():
            src = "radeon-cloud"
        row = {
            "model_id": m.get("model_id"),
            "provider": pname,
            "model": mname,
            "source_id": src,
            "price": by_id.get(src, {}).get(mname) if src else None,
        }
        if src in grouped:
            grouped[src].append(row)
    provs_out = []
    for prov in providers:
        meta = {k: prov.get(k) for k in ("id", "name", "status", "error", "fetched_at", "source_url", "page_url")}
        meta["monitored"] = grouped.get(prov["id"], [])
        provs_out.append(meta)
    return {"updated_at": snap["fetched_at"], "ttl": snap["ttl"], "providers": provs_out}


def build_data(raw_hours=24):
    hours = _safe_hours(raw_hours)
    now = int(time.time())
    since = now - hours * 3600
    bucket = _choose_bucket(hours)
    first_bucket = (since // bucket) * bucket
    buckets = []
    t = first_bucket
    while t <= now:
        buckets.append(t)
        t += bucket

    with db() as conn:
        models = [
            dict(r)
            for r in conn.execute("select * from models order by provider collate nocase, model collate nocase")
        ]
        rows = conn.execute(
            "select ts, model_id, status, ok, latency_ms, error from probes where ts >= ? order by ts",
            (since,),
        ).fetchall()
        latest_rows = conn.execute(
            """
            select p.* from probes p
            join (select model_id, max(id) as mid from probes group by model_id) x on p.id = x.mid
            """
        ).fetchall()
        total_probes = conn.execute("select count(*) from probes").fetchone()[0]
        rows24 = conn.execute(
            "select model_id, ok, latency_ms from probes where ts >= ?",
            (now - 24 * 3600,),
        ).fetchall()

    latest = {r["model_id"]: dict(r) for r in latest_rows}

    # 聚合 per model
    agg = {m["model_id"]: {"timeline": {}, "hourly": {}, "ok": 0, "total": 0} for m in models}
    for r in rows:
        a = agg.get(r["model_id"])
        if a is None:
            continue
        b = (r["ts"] // bucket) * bucket
        cell = a["timeline"].setdefault(b, [0, 0])
        cell[0] += r["ok"]
        cell[1] += 1
        if r["ok"]:
            a["ok"] += 1
        a["total"] += 1
        h = time.localtime(r["ts"]).tm_hour
        hc = a["hourly"].setdefault(h, [0, 0])
        hc[0] += r["ok"]
        hc[1] += 1

    models_out = []
    for m in models:
        mid = m["model_id"]
        a = agg[mid]
        models_out.append(
            {
                "model_id": mid,
                "provider": m["provider"] or "",
                "model": m["model"] or mid,
                "owned_by": m["owned_by"] or "",
                "first_seen": m["first_seen"],
                "last_seen": m["last_seen"],
                "latest": latest.get(mid),
                "uptime": (a["ok"] / a["total"]) if a["total"] else None,
                "samples": a["total"],
                "ok_count": a["ok"],
                "timeline": [a["timeline"].get(b) for b in buckets],
                "hourly": [a["hourly"].get(h) for h in range(24)],
            }
        )

    with _lock:
        state = dict(_state)

    cfg = get_config()
    return {
        "now": now,
        "hours": hours,
        "bucket_seconds": bucket,
        "buckets": buckets,
        "models": models_out,
        "quotas": get_quotas(),
        "recommendations": build_recommendations(models_out, latest, rows24, now),
        "total_probes": total_probes,
        "state": {
            "probing": state["probing"],
            "gateway_ok": state["gateway_ok"],
            "direct_models": state.get("direct_models"),
            "total_models": state.get("total_models"),
            "last_probe": state["last_probe"],
            "last_error": state["last_error"],
        },
        "interval": max(30, int(cfg.get("probe_interval_seconds") or 600)),
        "gateway": get_gateway_base(cfg),
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "ModelAvailability/1.0"

    def _send(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urlparse(self.path)
        if u.path in ("/", "/index.html"):
            try:
                body = (BASE_DIR / "index.html").read_bytes()
            except OSError:
                self._send(404, b"index.html not found", "text/plain; charset=utf-8")
                return
            self._send(200, body, "text/html; charset=utf-8")
        elif u.path in ("/pricing", "/pricing.html"):
            try:
                body = (BASE_DIR / "pricing.html").read_bytes()
            except OSError:
                self._send(404, b"pricing.html not found", "text/plain; charset=utf-8")
                return
            self._send(200, body, "text/html; charset=utf-8")
        elif u.path in ("/config", "/config.html"):
            try:
                body = (BASE_DIR / "config.html").read_bytes()
            except OSError:
                self._send(404, b"config.html not found", "text/plain; charset=utf-8")
                return
            self._send(200, body, "text/html; charset=utf-8")
        elif u.path in ("/favicon.svg", "/favicon.ico"):
            try:
                body = (BASE_DIR / "favicon.svg").read_bytes()
            except OSError:
                self._send(404, b"not found", "text/plain; charset=utf-8")
                return
            self._send(200, body, "image/svg+xml")
        elif u.path == "/apple-touch-icon.png":
            try:
                body = (BASE_DIR / "apple-touch-icon.png").read_bytes()
            except OSError:
                self._send(404, b"not found", "text/plain; charset=utf-8")
                return
            self._send(200, body, "image/png")
        elif u.path == "/api/pricing":
            body = json.dumps(build_pricing_data(), ensure_ascii=False).encode()
            self._send(200, body, "application/json; charset=utf-8")
        elif u.path == "/api/config":
            body = json.dumps(public_config(), ensure_ascii=False).encode()
            self._send(200, body, "application/json; charset=utf-8")
        elif u.path == "/api/data":
            hours = parse_qs(u.query).get("hours", ["24"])[0]
            body = json.dumps(build_data(hours), ensure_ascii=False).encode()
            self._send(200, body, "application/json; charset=utf-8")
        elif u.path == "/api/usage":
            pid = (parse_qs(u.query).get("provider", [""])[0] or "").strip()
            if not pid:
                self._send(400, b'{"error":"missing provider"}', "application/json; charset=utf-8")
                return
            body = json.dumps(get_usage(pid), ensure_ascii=False).encode()
            self._send(200, body, "application/json; charset=utf-8")
        elif u.path == "/api/health":
            body = json.dumps({"ok": True, "now": int(time.time())}).encode()
            self._send(200, body, "application/json; charset=utf-8")
        else:
            self._send(404, b"not found", "text/plain; charset=utf-8")

    def _read_json_body(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        raw = self.rfile.read(min(max(n, 0), 1024 * 1024))
        if not raw:
            return {}
        return json.loads(raw.decode("utf-8"))

    def do_POST(self):
        u = urlparse(self.path)
        if u.path == "/api/probe":
            with _lock:
                busy = _state["probing"]
            if not busy:
                threading.Thread(target=run_probe, args=("manual",), daemon=True).start()
            body = json.dumps({"started": not busy}).encode()
            self._send(200, body, "application/json; charset=utf-8")
        elif u.path == "/api/quotas/refresh":
            try:
                items = refresh_quotas(force=True)
                body = json.dumps({"ok": True, "count": len(items)}).encode()
            except Exception as e:
                body = json.dumps({"ok": False, "error": str(e)[:200]}).encode()
            self._send(200, body, "application/json; charset=utf-8")
        elif u.path == "/api/pricing/refresh":
            try:
                res = refresh_pricing(force=True)
                ok = sum(1 for p in res["providers"] if p["status"] == "ok")
                body = json.dumps({"ok": True, "providers_ok": ok, "providers_total": len(res["providers"])}).encode()
            except Exception as e:
                body = json.dumps({"ok": False, "error": str(e)[:200]}).encode()
            self._send(200, body, "application/json; charset=utf-8")
        elif u.path == "/api/config":
            try:
                payload = self._read_json_body()
                updates, errors = apply_config_updates(payload)
                if errors:
                    body = json.dumps({"ok": False, "errors": errors}, ensure_ascii=False).encode()
                    self._send(400, body, "application/json; charset=utf-8")
                    return
                body = json.dumps({"ok": True, "config": public_config()}, ensure_ascii=False).encode()
            except Exception as e:
                body = json.dumps({"ok": False, "errors": {"_": str(e)[:200]}}, ensure_ascii=False).encode()
                self._send(400, body, "application/json; charset=utf-8")
                return
            self._send(200, body, "application/json; charset=utf-8")
        elif u.path == "/api/config/reset":
            try:
                with db() as conn:
                    conn.execute("delete from settings")
                invalidate_config_cache()
                with _quota_lock:
                    _quota_state["fetched_at"] = 0
                    _quota_state["fingerprint"] = None
                _scheduler_wake.set()
                body = json.dumps({"ok": True, "config": public_config()}, ensure_ascii=False).encode()
            except Exception as e:
                body = json.dumps({"ok": False, "error": str(e)[:200]}, ensure_ascii=False).encode()
            self._send(200, body, "application/json; charset=utf-8")
        elif u.path == "/api/config/test-telegram":
            tg = load_telegram_config()
            if not _telegram_ready(tg):
                body = json.dumps({"ok": False, "error": "请先启用 Telegram 通知并填写 Bot Token 和 Chat ID"}, ensure_ascii=False).encode()
            else:
                msg = "🔔 模型可用性看板测试通知\nTelegram 告警链路正常。\n时间：" + time.strftime("%Y-%m-%d %H:%M:%S")
                ok = send_telegram(msg)
                body = json.dumps(
                    {"ok": ok, "error": "" if ok else "发送失败，请检查 Bot Token、Chat ID 及网络/代理"},
                    ensure_ascii=False,
                ).encode()
            self._send(200, body, "application/json; charset=utf-8")
        elif u.path == "/api/config/test-gateway":
            body = json.dumps(test_gateway_connection(), ensure_ascii=False).encode()
            self._send(200, body, "application/json; charset=utf-8")
        else:
            self._send(404, b"not found", "text/plain; charset=utf-8")

    def log_message(self, fmt, *args):
        if os.environ.get("AVAIL_VERBOSE"):
            super().log_message(fmt, *args)


def main():
    init_db()
    if len(sys.argv) > 1 and sys.argv[1] == "probe-once":
        ok = run_probe("cli")
        with db() as conn:
            last_ts = conn.execute("select max(ts) from probes").fetchone()[0]
            rows = conn.execute(
                "select model_id, status, ok, latency_ms, substr(error,1,80) e from probes where ts = ? order by model_id",
                (last_ts,),
            ).fetchall()
        print(f"probe ran={ok} rows={len(rows)}")
        for r in rows:
            mark = "OK " if r["ok"] else "FAIL"
            print(f"  {mark} {r['status']}\t{r['latency_ms']}ms\t{r['model_id']}\t{r['e']}")
        return

    if len(sys.argv) > 1 and sys.argv[1] == "notify-test":
        cfg = load_telegram_config()
        print("telegram enabled:", bool(cfg.get("enabled")), "| chats:", len(cfg.get("chat_ids") or []),
              "| thresholds:", json.dumps(cfg.get("thresholds") or {}, ensure_ascii=False))
        msg = "🔔 模型可用性看板测试通知\nTelegram 告警链路正常。\n时间：" + time.strftime("%Y-%m-%d %H:%M:%S")
        print("sent" if send_telegram(msg) else "send failed")
        return

    threading.Thread(target=scheduler, daemon=True).start()
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    cfg = get_config()
    print(
        f"[model-availability] http://{HOST}:{PORT}  interval={cfg.get('probe_interval_seconds')}s  "
        f"gateway={get_gateway_base(cfg)}",
        flush=True,
    )
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
