#!/usr/bin/env python3
"""Cherry Studio 模型可用性看板。

后台定时通过本地 API 网关（默认 127.0.0.1:23333）给每个已启用模型发一条
max_tokens=1 的最小请求，把结果写入本地 SQLite，并提供一个网页看板展示
不同时段的可用性。只依赖 Python 标准库。
"""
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
AI_DB = Path(os.environ.get(
    "CHERRY_SQLITE",
    Path.home() / "Library/Application Support/CherryStudio/Data/cherrystudio.sqlite",
))
GATEWAY = os.environ.get("GATEWAY_BASE", "http://127.0.0.1:23333/v1").rstrip("/")
INTERVAL = int(os.environ.get("PROBE_INTERVAL_SECONDS", "600"))
HOST = os.environ.get("HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "8765"))
PROBE_TIMEOUT = float(os.environ.get("PROBE_TIMEOUT_SECONDS", "45"))
MAX_WORKERS = int(os.environ.get("PROBE_WORKERS", "6"))
QUOTA_TTL = int(os.environ.get("QUOTA_TTL_SECONDS", "180"))
PRICING_TTL = int(os.environ.get("PRICING_TTL_SECONDS", "600"))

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

# 本地回环请求不走代理，避免被代理软件截走；外部平台请求走环境变量里的代理
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_ext_opener = urllib.request.build_opener()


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
            """
        )


def read_cherry_config():
    """从 Cherry Studio 自己的数据库里读取网关密钥和 provider 显示名。"""
    key, providers = None, {}
    try:
        uri = f"file:{AI_DB}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=3)
        try:
            row = conn.execute(
                "select value from preference where key='feature.api_gateway.api_key'"
            ).fetchone()
            if row and row[0]:
                raw = row[0]
                try:
                    key = json.loads(raw)
                except Exception:
                    key = raw.strip('"')
            for pid, name in conn.execute("select provider_id, name from user_provider"):
                providers[pid] = name
        finally:
            conn.close()
    except Exception:
        pass
    return (key or os.environ.get("CS_API_KEY")), providers


def fetch_models(key):
    req = urllib.request.Request(
        GATEWAY + "/models", headers={"Authorization": "Bearer " + key}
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
    with _ext_opener.open(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def http_get_text(url, timeout=15):
    req = urllib.request.Request(
        url,
        headers={"Accept": "text/plain, text/markdown, */*", "User-Agent": "CherryModelAvailability/1.0"},
    )
    with _ext_opener.open(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def _num(s):
    m = re.search(r"-?\d+(?:\.\d+)?", str(s or ""))
    return float(m.group(0)) if m else None


def read_enabled_providers():
    """读取已启用且配置了模型的 provider 及其首个启用密钥（仅本机使用，不外传）。"""
    out = []
    try:
        conn = sqlite3.connect(f"file:{AI_DB}?mode=ro", uri=True, timeout=3)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                """
                select p.provider_id, p.preset_provider_id, p.name, p.api_keys, p.endpoint_configs
                from user_provider p
                where p.is_enabled = 1
                  and exists (
                    select 1 from user_model m
                    where m.provider_id = p.provider_id and m.is_enabled = 1
                  )
                order by p.name collate nocase
                """
            ).fetchall()
            for r in rows:
                key = None
                try:
                    for k in json.loads(r["api_keys"] or "[]"):
                        if isinstance(k, dict) and k.get("isEnabled", True) and k.get("key"):
                            key = k["key"]
                            break
                        if isinstance(k, str) and k:
                            key = k
                            break
                except Exception:
                    pass
                base = ""
                try:
                    for cfg in json.loads(r["endpoint_configs"] or "{}").values():
                        if isinstance(cfg, dict) and cfg.get("baseUrl"):
                            base = cfg["baseUrl"]
                            break
                except Exception:
                    pass
                out.append({
                    "id": r["provider_id"],
                    "preset": r["preset_provider_id"] or r["provider_id"],
                    "name": r["name"],
                    "key": key,
                    "base": base,
                })
        finally:
            conn.close()
    except Exception:
        pass
    return out


def local_usage_today():
    """今日（本地时区）Cherry Studio 本地记录的用量汇总。"""
    lt = time.localtime()
    start_ms = int(time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))) * 1000
    out = {}
    try:
        conn = sqlite3.connect(f"file:{AI_DB}?mode=ro", uri=True, timeout=3)
        try:
            for pid, n, tok, cost, cur in conn.execute(
                """
                select provider_id, count(*), coalesce(sum(total_tokens), 0),
                       coalesce(sum(cost), 0), max(cost_currency)
                from ai_usage_record where created_at >= ?
                group by provider_id
                """,
                (start_ms,),
            ):
                out[pid] = {
                    "requests": int(n or 0),
                    "tokens": int(tok or 0),
                    "cost": float(cost or 0),
                    "currency": cur or "USD",
                }
        finally:
            conn.close()
    except Exception:
        pass
    return out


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
    if "teamorouter.com" in (p.get("base") or "").lower():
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
    bal = http_get_json(root + "/v1/billing/balance", p["key"])
    b = bal.get("balance") or {}
    cur = b.get("currency", "USD")
    now = int(time.time())
    lt = time.localtime()
    start = int(time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1)))
    details = []
    try:
        usage = http_get_json(f"{root}/v1/usage?start_time={start}&end_time={now}", p["key"])
        costs = http_get_json(f"{root}/v1/billing/costs?start_time={start}&end_time={now}", p["key"])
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
    acct = http_get_json("https://open.bigmodel.cn/api/biz/account/query-customer-account-report", p["key"])
    if acct.get("success") is False or (acct.get("code") not in (None, 200)):
        raise RuntimeError(acct.get("msg") or "账户接口返回异常")
    ad = acct.get("data") or {}
    try:
        balance = float(ad.get("availableBalance") if ad.get("availableBalance") is not None else (ad.get("balance") or 0))
    except (TypeError, ValueError):
        balance = 0.0
    packs = []
    try:
        pk = http_get_json("https://open.bigmodel.cn/api/biz/tokenAccounts/list/my", p["key"])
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
    for url in (origin + "/v1/user/balance", origin + "/user/balance"):
        try:
            d = http_get_json(url, p["key"], timeout=8)
        except urllib.error.HTTPError as e:
            if e.code in (404, 405):
                not_found = True
            else:
                last_err = e
            continue
        except Exception as e:
            last_err = e
            continue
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


def build_quotas():
    providers = read_enabled_providers()
    local = local_usage_today()
    now = int(time.time())

    def fetch(p):
        try:
            preset = p.get("preset") or p["id"]
            base = (p.get("base") or "").lower()
            if not p.get("key"):
                r = quota_entry(p, "unknown", "剩余用量", "—", "托管或本地服务，无余额接口", status="unsupported")
            elif preset == "deepseek":
                r = quota_deepseek(p)
            elif preset == "zhipu":
                r = quota_zhipu(p)
            elif preset == "radeon-cloud":
                r = quota_amd(p)
            elif "teamorouter.com" in base:
                r = quota_teamorouter(p)
            else:
                r = quota_generic(p)
        except UnsupportedQuota as e:
            r = quota_entry(p, "unknown", "剩余用量", "—", str(e) or "该平台未提供余额查询接口", status="unsupported")
        except Exception as e:
            r = quota_entry(p, "unknown", "剩余用量", "—", "获取失败", status="error", error=str(e)[:200])
        r["local"] = local.get(p["id"])
        r["updated_at"] = now
        return r

    with ThreadPoolExecutor(max_workers=4) as ex:
        return list(ex.map(fetch, providers))


def _quota_fingerprint():
    """已启用服务商（含名称/密钥尾号/接口地址）的指纹，用于发现服务商增删改。"""
    return tuple(sorted(
        (p["id"], p["name"], p.get("preset") or "", (p.get("key") or "")[-6:], p.get("base") or "")
        for p in read_enabled_providers()
    ))


def refresh_quotas(force=False):
    with _quota_refresh_lock:
        if not force and time.time() - _quota_state["fetched_at"] < 5:
            return _quota_state["providers"]
        items = build_quotas()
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
    with _quota_lock:
        fetched = _quota_state["fetched_at"]
        items = list(_quota_state["providers"])
        old_fp = _quota_state.get("fingerprint")
    fp = _quota_fingerprint()
    changed = fp != old_fp
    stale = time.time() - fetched > QUOTA_TTL
    if (changed or stale) and not _quota_refresh_lock.locked():
        if fetched == 0 or changed:
            # 服务商列表/配置发生变化时同步刷新，刷新页面即可看到最新用量卡片
            refresh_quotas(force=True)
            with _quota_lock:
                fetched = _quota_state["fetched_at"]
                items = list(_quota_state["providers"])
        else:
            threading.Thread(target=refresh_quotas, daemon=True).start()
    return {"fetched_at": fetched, "ttl": QUOTA_TTL, "providers": items}


# ---------------------------------------------------------------------------
# Telegram 通知
# ---------------------------------------------------------------------------

def load_telegram_config():
    try:
        with open(TELEGRAM_CONFIG, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"enabled": False}


def _telegram_ready(cfg):
    return bool(cfg.get("enabled") and cfg.get("bot_token") and cfg.get("chat_ids"))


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
    recovery = bool(cfg.get("notify_recovery", True))
    now = int(time.time())
    gw_down = all(
        (not r["ok"]) and r["status"] == 0 and "本地网关不可达" in (r.get("error") or "")
        for r in results
    )
    with db() as conn:
        names = {
            r["model_id"]: (r["provider"], r["model"])
            for r in conn.execute("select model_id, provider, model from models")
        }
        state = _notify_state(conn)
    if gw_down:
        prev = state.get("gateway")
        if not prev or prev[0] != "down":
            with db() as conn:
                _notify_state_set(conn, "gateway", "down", now)
            send_telegram("⚠️ 模型监测异常\n本地 API 网关不可达，本轮所有模型探测失败。\n时间：" + _ts_str(now))
        return

    def label(mid):
        p, m = names.get(mid) or ("", mid)
        return f"{p} / {m}" if p else m

    updates = []
    gateway_was_down = bool(state.get("gateway") and state["gateway"][0] == "down")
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
        [mid for mid in result_by_id if (not result_by_id[mid]["ok"]) and streaks[mid] >= 2],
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
        send_telegram("✅ 本地 API 网关已恢复，模型探测恢复正常。\n时间：" + _ts_str(now))
    if newly:
        # 只提醒本次新达到「连续两次失败」的模型；已通知过且尚未恢复的模型不重复提醒
        lines = [f"⚠️ {len(newly)} 个模型连续两次探测失败"]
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
    cfg = load_telegram_config()
    if not _telegram_ready(cfg):
        return
    token = cfg["bot_token"]
    allowed = {str(c) for c in (cfg.get("chat_ids") or [])}
    offset = None
    # 丢弃历史积压消息，避免回复很久以前的消息
    try:
        data = _telegram_get(token, "getUpdates", {"timeout": 0, "limit": 100}, timeout=15)
        for u in data.get("result", []):
            offset = max(offset or 0, int(u.get("update_id", 0)) + 1)
    except Exception:
        pass
    while True:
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


def probe_one(key, model_id):
    t0 = time.time()
    payload = {
        "model": model_id,
        "messages": [{"role": "user", "content": "ping"}],
        "max_tokens": 1,
        "stream": False,
    }
    req = urllib.request.Request(
        GATEWAY + "/chat/completions",
        data=json.dumps(payload).encode(),
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
        method="POST",
    )
    status, ok, err = 0, 0, ""
    try:
        with _opener.open(req, timeout=PROBE_TIMEOUT) as r:
            r.read()
            status = r.status
            ok = 1 if 200 <= status < 300 else 0
    except urllib.error.HTTPError as e:
        status = e.code
        body = e.read().decode("utf-8", "replace")
        try:
            msg = json.loads(body).get("error", {}).get("message")
            err = msg or body
        except Exception:
            err = body
        err = err.strip()[:240]
    except Exception as e:
        status, err = 0, str(e)[:240]
    return {
        "model_id": model_id,
        "status": status,
        "ok": ok,
        "latency_ms": int((time.time() - t0) * 1000),
        "error": err,
    }


def run_probe(reason="scheduled"):
    """执行一轮完整探测；若上一轮还没结束则直接返回 False。"""
    with _lock:
        if _state["probing"]:
            return False
        _state["probing"] = True
    try:
        key, providers = read_cherry_config()
        listed = None
        gw_err = None
        try:
            listed = fetch_models(key)
        except Exception as e:
            gw_err = f"本地网关不可达: {e}"

        with db() as conn:
            if listed is not None:
                seen = set()
                for m in listed:
                    mid = m.get("id")
                    if not mid:
                        continue
                    seen.add(mid)
                    pid, _, mname = mid.partition(":")
                    pname = providers.get(pid) or m.get("owned_by") or pid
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
                # 网关成功返回模型列表时，清理已经从 Cherry Studio 删除/停用的模型，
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
                model_ids = [r["model_id"] for r in conn.execute("select model_id from models")]

        if listed is not None:
            results = []
            with ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
                futs = [ex.submit(probe_one, key, mid) for mid in model_ids]
                for f in as_completed(futs):
                    results.append(f.result())
        else:
            # 网关本身挂了：给已知模型统一记一条失败，时间线上能体现整段不可用
            results = [
                {"model_id": mid, "status": 0, "ok": 0, "latency_ms": 0, "error": gw_err}
                for mid in model_ids
            ]

        ts = int(time.time())
        with db() as conn:
            conn.executemany(
                "insert into probes(ts, model_id, status, ok, latency_ms, error) values(?,?,?,?,?,?)",
                [
                    (ts, r["model_id"], r["status"], r["ok"], r["latency_ms"], r["error"])
                    for r in results
                ],
            )
        with _lock:
            _state.update(gateway_ok=gw_err is None, last_probe=ts, last_error=gw_err)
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
        time.sleep(INTERVAL)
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

    with ThreadPoolExecutor(max_workers=4) as ex:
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
    with _pricing_lock:
        fetched = _pricing_state["fetched_at"]
        providers = list(_pricing_state["providers"])
    if time.time() - fetched > PRICING_TTL and not _pricing_refresh_lock.locked():
        if fetched == 0:
            refresh_pricing()
        else:
            threading.Thread(target=refresh_pricing, daemon=True).start()
        with _pricing_lock:
            fetched = _pricing_state["fetched_at"]
            providers = list(_pricing_state["providers"])
    return {"fetched_at": fetched, "ttl": PRICING_TTL, "providers": providers}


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
            "last_probe": state["last_probe"],
            "last_error": state["last_error"],
        },
        "interval": INTERVAL,
        "gateway": GATEWAY,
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
        elif u.path == "/api/data":
            hours = parse_qs(u.query).get("hours", ["24"])[0]
            body = json.dumps(build_data(hours), ensure_ascii=False).encode()
            self._send(200, body, "application/json; charset=utf-8")
        elif u.path == "/api/health":
            body = json.dumps({"ok": True, "now": int(time.time())}).encode()
            self._send(200, body, "application/json; charset=utf-8")
        else:
            self._send(404, b"not found", "text/plain; charset=utf-8")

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
    print(
        f"[model-availability] http://{HOST}:{PORT}  interval={INTERVAL}s  gateway={GATEWAY}",
        flush=True,
    )
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
