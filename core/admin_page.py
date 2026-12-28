"""Plus 管理台：挂在 Webhook 端口的 ``/admin`` SQLite 编辑页。

- ``GET /admin``：单页 HTML（无外部资源）
- ``/admin/api/*``：JSON 接口，全部需要 ``X-Admin-Token``
  （或 ``Authorization: Bearer <token>``）
- 令牌来自配置 ``web_server.admin_token``；留空 = 管理 API 关闭（503）

管理对象是独立的 ``plus.sqlite3``：VIP 用户、条款记录、token 统计。
不触碰上游 ``dailylimit.sqlite3`` 的额度桶；要改每日上限仍用
``/limit set <uid> <次数>`` 或插件页的“用户限制”。
"""

from __future__ import annotations

import datetime
import hmac
import json
import re
from typing import Any

MAX_ADMIN_BODY = 64 * 1024
_VIP_LEVELS = ("normal", "monthly", "quarterly")
_TOKEN_SCOPES = ("daily", "monthly")


def _json(status: int, payload: dict[str, Any]) -> tuple[int, str, bytes]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return status, "application/json; charset=utf-8", data


def _error(status: int, message: str) -> tuple[int, str, bytes]:
    return _json(status, {"ok": False, "error": message})


def _ok(data: Any) -> tuple[int, str, bytes]:
    return _json(200, {"ok": True, "data": data})


def _configured_token(plugin) -> str:
    ws = plugin.config.get("web_server", {}) or {}
    return str(ws.get("admin_token") or "").strip()


_ADMIN_PATH_RE = re.compile(r"^/[A-Za-z0-9_-]{2,128}$")


def admin_base_path(plugin) -> str:
    """Return the configured hidden admin base path (e.g. ``/dlp-xxxx``).

    ``web_server.admin_path`` is intentionally configurable so the management
    UI does not have to live at a publicly guessable fixed route. Invalid or
    conflicting values fall back to ``/admin`` for backwards compatibility.
    """
    ws = plugin.config.get("web_server", {}) or {}
    raw = str(ws.get("admin_path") or "/admin").strip()
    if not raw.startswith("/"):
        raw = "/" + raw
    raw = raw.rstrip("/") or "/admin"
    if not _ADMIN_PATH_RE.fullmatch(raw):
        return "/admin"
    return raw


def is_admin_route(plugin, route: str) -> bool:
    base = admin_base_path(plugin)
    route = (route or "/").rstrip("/") or "/"
    return route == base or route.startswith(base + "/api/")


def _header_token(headers) -> str:
    token = ""
    try:
        token = str(headers.get("X-Admin-Token") or "").strip()
    except Exception:  # noqa: BLE001
        token = ""
    if token:
        return token
    try:
        auth = str(headers.get("Authorization") or "").strip()
    except Exception:  # noqa: BLE001
        return ""
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return ""


def _authorize(plugin, headers) -> tuple[int, str, bytes] | None:
    configured = _configured_token(plugin)
    if not configured:
        return _error(
            503,
            "管理页未启用：请先在插件配置 web_server.admin_token 设置令牌",
        )
    token = _header_token(headers)
    if not token:
        return _error(401, "缺少 X-Admin-Token")
    if not hmac.compare_digest(token, configured):
        return _error(403, "管理令牌不正确")
    return None


def _q1(query: dict[str, list[str]], name: str, default: str = "") -> str:
    values = query.get(name) or []
    return str(values[0]) if values else default


def _clean_uid(value: Any) -> str:
    uid = str(value if value is not None else "").strip()
    if not uid or len(uid) > 64 or any(ch.isspace() for ch in uid):
        return ""
    return uid


def _parse_date(value: Any) -> str | None:
    text = str(value if value is not None else "").strip()
    if not text:
        return None
    try:
        datetime.date.fromisoformat(text)
    except ValueError:
        return None
    return text


def _parse_int(value: Any, lo: int = 0, hi: int = 99999) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    if number < lo or number > hi:
        return None
    return number


def _levels(plugin) -> dict[str, int]:
    vm = plugin.vip_manager
    return {level: vm.get_daily_limit_by_level(level) for level in _VIP_LEVELS}


def handle_admin_request(
    plugin,
    method: str,
    path: str,
    query: dict[str, list[str]],
    body: bytes,
    headers,
) -> tuple[int, str, bytes]:
    """处理配置的管理台路径与其 ``api/*``；返回 (status, content_type, body)。"""
    method = method.upper()
    route = (path or "/").rstrip("/") or "/"
    base = admin_base_path(plugin)

    if route == base:
        if method != "GET":
            return _error(405, "Method Not Allowed")
        html = ADMIN_HTML.replace("__ADMIN_BASE__", base)
        return 200, "text/html; charset=utf-8", html.encode("utf-8")

    api_prefix = base + "/api/"
    if not route.startswith(api_prefix):
        return _error(404, "not found")

    denied = _authorize(plugin, headers)
    if denied is not None:
        return denied

    endpoint = route[len(api_prefix) :]
    store = plugin.plus_store

    if method == "GET":
        if endpoint == "overview":
            today = datetime.date.today().strftime("%Y-%m-%d")
            return _ok(
                {
                    "plugin_version": plugin.plugin_version,
                    "db_path": str(store.path),
                    "now": datetime.datetime.now().isoformat(timespec="seconds"),
                    "admin": store.admin_stats(),
                    "terms": plugin.user_terms.stats(),
                    "today_tokens": store.token_summary(today),
                    "levels": _levels(plugin),
                }
            )
        if endpoint == "users":
            q = _q1(query, "q")
            limit = _parse_int(_q1(query, "limit", "200"), 1, 1000) or 200
            return _ok(
                {
                    "users": store.search_users(q, limit=limit),
                    "levels": _levels(plugin),
                    "counts": store.admin_stats(),
                }
            )
        if endpoint == "tokens":
            scope = _q1(query, "scope", "daily").strip().lower()
            if scope not in _TOKEN_SCOPES:
                return _error(400, "scope 只能是 daily/monthly")
            today = datetime.date.today()
            if scope == "daily":
                key = today.strftime("%Y-%m-%d")
            else:
                key = today.strftime("%Y-%m")
            if _q1(query, "key"):
                key = _q1(query, "key")
                if _parse_date(key) is None and len(key) != 7:
                    return _error(400, "key 格式应为 YYYY-MM-DD 或 YYYY-MM")
            return _ok({"scope": scope, "key": key, "rows": store.token_top(scope, key)})
        if endpoint == "terms":
            return _ok(
                {
                    "revision": plugin.user_terms.revision(),
                    "terms": store.terms_all(),
                }
            )
        return _error(404, "未知接口")

    if method != "POST":
        return _error(405, "Method Not Allowed")

    try:
        payload = json.loads(body.decode("utf-8")) if body else {}
    except (UnicodeDecodeError, ValueError):
        return _error(400, "请求体不是合法 JSON")
    if not isinstance(payload, dict):
        return _error(400, "请求体必须是 JSON 对象")

    if endpoint == "user/save":
        return _handle_user_save(plugin, payload)
    if endpoint == "user/grant":
        return _handle_user_grant(plugin, payload)
    if endpoint == "user/delete":
        return _handle_user_delete(plugin, payload)
    if endpoint == "terms/reset":
        return _handle_terms_reset(plugin, payload)
    return _error(404, "未知接口")


def _handle_user_save(plugin, payload: dict[str, Any]):
    uid = _clean_uid(payload.get("user_id"))
    if not uid:
        return _error(400, "user_id 不能为空")

    updates: dict[str, Any] = {}
    if "vip_level" in payload:
        level = str(payload.get("vip_level") or "").strip()
        if level not in _VIP_LEVELS:
            return _error(400, "vip_level 只能是 normal/monthly/quarterly")
        updates["vip_level"] = level
    if "vip_expire" in payload:
        raw = payload.get("vip_expire")
        if raw in (None, ""):
            updates["vip_expire"] = None
        else:
            expire = _parse_date(raw)
            if expire is None:
                return _error(400, "vip_expire 格式应为 YYYY-MM-DD 或留空")
            updates["vip_expire"] = expire
    if updates.get("vip_level") == "normal":
        updates["vip_expire"] = None
    for field in ("daily_limit", "remaining"):
        if field in payload:
            value = _parse_int(payload.get(field))
            if value is None:
                return _error(400, f"{field} 必须是 0-99999 的整数")
            updates[field] = value
    if "limit_override" in payload:
        raw = payload.get("limit_override")
        if raw in (None, ""):
            updates["limit_override"] = None
        else:
            value = _parse_int(raw)
            if value is None:
                return _error(400, "limit_override 必须是 0-99999 的整数或留空")
            updates["limit_override"] = value
    if "last_reset" in payload:
        raw = payload.get("last_reset")
        if raw in (None, ""):
            updates["last_reset"] = ""
        else:
            reset = _parse_date(raw)
            if reset is None:
                return _error(400, "last_reset 格式应为 YYYY-MM-DD 或留空")
            updates["last_reset"] = reset
    if not updates:
        return _error(400, "没有可保存的字段")

    user = plugin.plus_store.update_user(uid, updates)
    try:
        plugin.logger.log_info("Plus 管理台修改用户 {}: {}", uid, sorted(updates))
    except Exception:  # noqa: BLE001 - logging must not break the response
        pass
    return _ok({"user": {"user_id": uid, **user}})


def _handle_user_grant(plugin, payload: dict[str, Any]):
    uid = _clean_uid(payload.get("user_id"))
    if not uid:
        return _error(400, "user_id 不能为空")
    level = str(
        payload.get("level") or payload.get("vip_level") or "monthly"
    ).strip()
    if level not in _VIP_LEVELS:
        return _error(400, "level 只能是 normal/monthly/quarterly")

    vm = plugin.vip_manager
    if level == "normal":
        user = vm.downgrade_to_normal(uid)
    else:
        default_days = 30 if level == "monthly" else 90
        days = _parse_int(payload.get("days") or default_days, 1, 3650)
        if days is None:
            return _error(400, "days 必须是 1-3650 的整数")
        if level == "monthly":
            user = vm.upgrade_to_monthly(uid, days)
        else:
            user = vm.upgrade_to_quarterly(uid, days)
    try:
        plugin.logger.log_info("Plus 管理台赠送 {} -> {}", uid, level)
    except Exception:  # noqa: BLE001
        pass
    return _ok({"user": {"user_id": uid, **user}})


def _handle_user_delete(plugin, payload: dict[str, Any]):
    uid = _clean_uid(payload.get("user_id"))
    if not uid:
        return _error(400, "user_id 不能为空")
    deleted = plugin.plus_store.delete_user(uid)
    try:
        plugin.logger.log_info("Plus 管理台删除用户 {}（deleted={}）", uid, deleted)
    except Exception:  # noqa: BLE001
        pass
    return _ok({"user_id": uid, "deleted": deleted})


def _handle_terms_reset(plugin, payload: dict[str, Any]):
    scope_id = str(payload.get("scope_id") or "").strip()
    if not scope_id:
        return _error(400, "scope_id 不能为空")
    removed = plugin.user_terms.reset(scope_id)
    try:
        plugin.logger.log_info("Plus 管理台重置条款记录 {}", scope_id)
    except Exception:  # noqa: BLE001
        pass
    return _ok({"scope_id": scope_id, "removed": removed})


ADMIN_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Daily Limit Plus · 管理台</title>
<style>
:root{
  --primary:#2563eb;--primary-hover:#1d4ed8;--primary-light:#dbeafe;
  --cta:#f97316;--success:#16a34a;--success-light:#dcfce7;
  --warning:#ca8a04;--danger:#dc2626;--danger-light:#fee2e2;
  --bg:#f1f5f9;--surface:#fff;--surface-2:#f8fafc;
  --border:#e2e8f0;--border-strong:#cbd5e1;
  --text:#1e293b;--muted:#64748b;--muted-2:#94a3b8;
  --shadow-sm:0 1px 2px rgba(15,23,42,.05);
  --shadow:0 4px 6px -1px rgba(15,23,42,.07),0 2px 4px -2px rgba(15,23,42,.05);
  --shadow-lg:0 10px 15px -3px rgba(15,23,42,.08),0 4px 6px -4px rgba(15,23,42,.04);
  --radius:12px;--radius-sm:8px;--sidebar-w:228px;
  --font:"Fira Sans",-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;
  --mono:"Fira Code",ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;
}
*{box-sizing:border-box}
html,body{height:100%}
body{margin:0;background:var(--bg);color:var(--text);font-family:var(--font);line-height:1.5;-webkit-font-smoothing:antialiased}
button,input,select{font:inherit}
button{cursor:pointer}
a{color:var(--primary);text-decoration:none}
.hidden{display:none!important}
.muted{color:var(--muted)}
.mono{font-family:var(--mono);font-size:12px}

/* login */
.login-view{min-height:100vh;display:flex;align-items:center;justify-content:center;padding:24px;background:
  radial-gradient(900px 500px at 10% 0%,#dbeafe 0,transparent 55%),
  radial-gradient(700px 450px at 100% 100%,#ffedd5 0,transparent 55%),var(--bg)}
.login-card{width:100%;max-width:410px;background:var(--surface);border:1px solid var(--border);border-radius:16px;box-shadow:var(--shadow-lg);padding:32px}
.login-brand{width:48px;height:48px;border-radius:14px;background:var(--primary-light);color:var(--primary);display:flex;align-items:center;justify-content:center;margin-bottom:16px}
.login-brand svg{width:26px;height:26px}
.login-card h1{font-size:22px;margin:0 0 6px;letter-spacing:-.02em}
.login-card p{margin:0 0 22px;color:var(--muted);font-size:14px}
.field-label{display:block;font-size:13px;font-weight:600;margin:0 0 6px}
.input{width:100%;padding:10px 12px;border:1px solid var(--border-strong);border-radius:var(--radius-sm);background:var(--surface);color:var(--text);outline:none;transition:border-color .15s,box-shadow .15s}
.input:focus{border-color:var(--primary);box-shadow:0 0 0 3px rgba(37,99,235,.14)}
.btn{display:inline-flex;align-items:center;justify-content:center;gap:6px;padding:8px 13px;border:1px solid var(--border-strong);border-radius:var(--radius-sm);background:var(--surface);color:var(--text);font-size:13px;font-weight:600;transition:background .15s,border-color .15s,color .15s}
.btn:hover{background:var(--surface-2);border-color:var(--muted-2)}
.btn.primary{background:var(--primary);border-color:var(--primary);color:#fff}
.btn.primary:hover{background:var(--primary-hover);border-color:var(--primary-hover)}
.btn.ghost{background:transparent;border-color:transparent;color:var(--muted)}
.btn.ghost:hover{background:var(--surface-2);color:var(--text)}
.btn.danger{color:var(--danger);border-color:#fecaca}
.btn.danger:hover{background:var(--danger-light)}
.btn.small{padding:5px 9px;font-size:12px}
.status{font-size:13px;color:var(--muted);margin-top:10px;min-height:20px}
.status.err{color:var(--danger)}

/* app layout */
.app{min-height:100vh}
.sidebar{position:fixed;inset:0 auto 0 0;width:var(--sidebar-w);background:var(--surface);border-right:1px solid var(--border);display:flex;flex-direction:column;z-index:10}
.brand{display:flex;align-items:center;gap:10px;padding:20px 16px;border-bottom:1px solid var(--border);font-weight:700;font-size:15px;letter-spacing:-.01em}
.brand-mark{width:30px;height:30px;border-radius:9px;background:var(--primary-light);color:var(--primary);display:flex;align-items:center;justify-content:center;flex:none}
.brand-mark svg{width:18px;height:18px}
.nav{padding:12px 8px;display:flex;flex-direction:column;gap:3px;flex:1}
.nav-item{display:flex;align-items:center;gap:10px;width:100%;padding:9px 12px;border:0;border-radius:var(--radius-sm);background:none;color:var(--muted);font-size:13.5px;font-weight:600;text-align:left;transition:background .15s,color .15s}
.nav-item:hover{background:var(--surface-2);color:var(--text)}
.nav-item.active{background:var(--primary-light);color:var(--primary)}
.nav-item svg{width:17px;height:17px;flex:none}
.sidebar-footer{padding:12px;border-top:1px solid var(--border);display:flex;align-items:center;justify-content:space-between;gap:8px}
.conn{display:flex;align-items:center;gap:6px;font-size:12px;color:var(--muted)}
.dot{width:7px;height:7px;border-radius:50%;background:var(--success);box-shadow:0 0 0 3px var(--success-light)}
.main{margin-left:var(--sidebar-w);min-width:0}
.topbar{display:flex;align-items:center;justify-content:space-between;gap:16px;padding:20px 28px;background:var(--surface);border-bottom:1px solid var(--border);position:sticky;top:0;z-index:5}
.topbar h2{margin:0;font-size:18px;letter-spacing:-.01em}
.topbar .sub{font-size:12.5px;color:var(--muted);margin-top:2px}
.content{padding:24px 28px 44px;max-width:1320px}
.tab-panel{display:none}
.tab-panel.active{display:block}

/* cards/stats */
.card{background:var(--surface);border:1px solid var(--border);border-radius:var(--radius);box-shadow:var(--shadow-sm);margin-bottom:18px;overflow:hidden}
.card-head{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;padding:14px 16px;border-bottom:1px solid var(--border)}
.card-head h3{margin:0;font-size:14px;letter-spacing:-.01em}
.card-body{padding:16px}
.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:14px;margin-bottom:18px}
.stat-card{background:var(--surface);border:1px solid var(--border);border-radius:var(--radius);box-shadow:var(--shadow-sm);padding:16px}
.stat-label{font-size:12px;color:var(--muted);display:flex;align-items:center;gap:6px}
.stat-value{font-size:26px;font-weight:700;letter-spacing:-.03em;margin-top:6px;line-height:1.15}
.stat-sub{font-size:11.5px;color:var(--muted-2);margin-top:4px}
.kv{display:grid;grid-template-columns:150px 1fr;gap:8px 16px;font-size:13px}
.kv dt{color:var(--muted)}
.kv dd{margin:0;word-break:break-all}
.grid2{display:grid;grid-template-columns:repeat(auto-fit,minmax(360px,1fr));gap:18px;align-items:start}
.grid2 .card{margin-bottom:0}

/* forms */
.form-row{display:flex;gap:10px;flex-wrap:wrap;align-items:flex-end}
.form-group{display:flex;flex-direction:column;gap:5px;min-width:120px}
.form-group.grow{flex:1;min-width:180px}
.form-group label{font-size:12px;color:var(--muted);font-weight:600}
.form-actions{display:flex;gap:8px;align-items:center;margin-top:12px;flex-wrap:wrap}
.hint{font-size:12px;color:var(--muted);margin-top:10px}
.msg{font-size:12.5px;margin-top:10px;min-height:18px}
.msg.ok{color:var(--success)}
.msg.err{color:var(--danger)}

/* table */
.table-wrap{overflow-x:auto}
table{width:100%;border-collapse:collapse;font-size:13px}
th,td{padding:10px 14px;border-bottom:1px solid var(--border);text-align:left;vertical-align:middle;white-space:nowrap}
th{font-size:11.5px;color:var(--muted);font-weight:700;background:var(--surface-2);text-transform:uppercase;letter-spacing:.03em}
tbody tr:hover{background:var(--surface-2)}
tbody tr:last-child td{border-bottom:0}
.badge{display:inline-flex;align-items:center;padding:2px 8px;border-radius:999px;font-size:11.5px;font-weight:700}
.badge.normal{background:#e2e8f0;color:#475569}
.badge.monthly{background:var(--primary-light);color:var(--primary)}
.badge.quarterly{background:#fef3c7;color:#b45309}
.badge.signed{background:var(--success-light);color:var(--success)}
.badge.empty{background:#f1f5f9;color:var(--muted)}
.empty-row{text-align:center;color:var(--muted);padding:26px 14px!important}

@media(max-width:860px){
  .sidebar{position:static;width:auto;height:auto;flex-direction:row;align-items:center;border-right:0;border-bottom:1px solid var(--border);overflow-x:auto}
  .brand{padding:12px 14px;border-bottom:0;white-space:nowrap}
  .nav{flex-direction:row;padding:8px;flex:none}
  .nav-item{width:auto;white-space:nowrap;padding:7px 10px}
  .sidebar-footer{display:none}
  .main{margin-left:0}
  .topbar{padding:14px 16px}
  .content{padding:16px 16px 36px}
  .kv{grid-template-columns:1fr}
  .grid2{grid-template-columns:1fr}
}
</style>
</head>
<body>
<div id="loginView" class="login-view">
  <div class="login-card">
    <div class="login-brand">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3l7 4v5c0 4.5-3 7.5-7 9-4-1.5-7-4.5-7-9V7l7-4z"/><path d="M9 12l2 2 4-4"/></svg>
    </div>
    <h1>Daily Limit Plus</h1>
    <p>输入管理令牌，管理 VIP 用户、额度覆盖与条款记录。</p>
    <form id="loginForm">
      <label class="field-label" for="token">管理令牌</label>
      <input id="token" class="input" type="password" autocomplete="off" placeholder="web_server.admin_token" required>
      <div class="form-actions">
        <button class="btn primary" type="submit" style="width:100%">连接管理台</button>
      </div>
    </form>
    <div id="loginStatus" class="status"></div>
  </div>
</div>

<div id="appView" class="app hidden">
  <aside class="sidebar">
    <div class="brand">
      <span class="brand-mark">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3l7 4v5c0 4.5-3 7.5-7 9-4-1.5-7-4.5-7-9V7l7-4z"/><path d="M9 12l2 2 4-4"/></svg>
      </span>
      <span>Daily Limit Plus</span>
    </div>
    <nav class="nav">
      <button class="nav-item active" data-tab="overview" data-title="概览">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/></svg>
        概览
      </button>
      <button class="nav-item" data-tab="users" data-title="用户管理">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="9" cy="8" r="3.5"/><path d="M2.5 20c0-3.6 2.9-6.5 6.5-6.5s6.5 2.9 6.5 6.5"/><path d="M17 11v6M14 14h6"/></svg>
        用户管理
      </button>
      <button class="nav-item" data-tab="tokens" data-title="Token 统计">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M4 20V10M10 20V4M16 20v-7M22 20H2"/></svg>
        Token 统计
      </button>
      <button class="nav-item" data-tab="terms" data-title="条款记录">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M6 3h9l3 3v15H6z"/><path d="M9 10h6M9 14h6M9 18h4"/></svg>
        条款记录
      </button>
    </nav>
    <div class="sidebar-footer">
      <span class="conn"><span class="dot"></span><span id="connText">已连接</span></span>
      <button class="btn ghost small" id="logout">退出</button>
    </div>
  </aside>

  <div class="main">
    <header class="topbar">
      <div>
        <h2 id="pageTitle">概览</h2>
        <div class="sub" id="pageSub">DailyLimit Plus 管理台</div>
      </div>
      <button class="btn" id="refreshBtn">刷新</button>
    </header>

    <main class="content">
      <section id="tab-overview" class="tab-panel active">
        <div class="stats" id="stats"></div>
        <div class="card">
          <div class="card-head"><h3>系统信息</h3></div>
          <div class="card-body"><dl class="kv" id="systemInfo"></dl></div>
        </div>
      </section>

      <section id="tab-users" class="tab-panel">
        <div class="card">
          <div class="card-head">
            <h3>用户 / VIP</h3>
            <div class="form-row">
              <input id="q" class="input" placeholder="搜索 QQ / user_id" style="width:220px" oninput="debounceUsers()">
              <button class="btn" onclick="loadUsers()">搜索</button>
            </div>
          </div>
          <div class="table-wrap">
            <table>
              <thead><tr>
                <th>QQ / user_id</th><th>等级</th><th>到期</th><th>每日额度</th><th>上限覆盖</th><th>剩余</th><th>上次重置</th><th>操作</th>
              </tr></thead>
              <tbody id="users"></tbody>
            </table>
          </div>
        </div>

        <div class="grid2">
          <div class="card">
            <div class="card-head"><h3>编辑用户</h3><span class="muted" style="font-size:12px">直接写 plus.sqlite3</span></div>
            <div class="card-body">
              <form id="editForm">
                <div class="form-row">
                  <div class="form-group grow"><label>QQ / user_id</label><input id="f_uid" class="input" required></div>
                  <div class="form-group"><label>VIP 等级</label>
                    <select id="f_level" class="input"><option value="normal">normal 普通</option><option value="monthly">monthly 月度</option><option value="quarterly">quarterly 季度</option></select>
                  </div>
                </div>
                <div class="form-row" style="margin-top:10px">
                  <div class="form-group"><label>到期日</label><input id="f_expire" class="input" placeholder="YYYY-MM-DD"></div>
                  <div class="form-group"><label>每日额度</label><input id="f_daily" class="input" type="number" min="0" max="99999"></div>
                  <div class="form-group"><label>上限覆盖</label><input id="f_override" class="input" type="number" min="0" max="99999" placeholder="留空=按等级"></div>
                  <div class="form-group"><label>剩余</label><input id="f_remaining" class="input" type="number" min="0" max="99999"></div>
                </div>
                <div class="form-row" style="margin-top:10px">
                  <div class="form-group"><label>上次重置</label><input id="f_reset" class="input" placeholder="YYYY-MM-DD"></div>
                </div>
                <div class="form-actions">
                  <button class="btn primary" type="submit">保存</button>
                  <button class="btn danger" type="button" id="deleteBtn">删除此用户</button>
                </div>
                <div class="hint">到期留空 = 不过期；normal 会清空到期。上限覆盖优先于等级额度，留空恢复按等级。</div>
                <div id="editMsg" class="msg"></div>
              </form>
            </div>
          </div>

          <div class="card">
            <div class="card-head"><h3>赠送会员</h3><span class="muted" style="font-size:12px">自动续期</span></div>
            <div class="card-body">
              <form id="grantForm">
                <div class="form-row">
                  <div class="form-group grow"><label>QQ / user_id</label><input id="g_uid" class="input" required></div>
                  <div class="form-group"><label>类型</label>
                    <select id="g_level" class="input"><option value="monthly">月度 +30 天</option><option value="quarterly">季度 +90 天</option><option value="normal">降为普通</option></select>
                  </div>
                </div>
                <div class="form-row" style="margin-top:10px">
                  <div class="form-group"><label>天数</label><input id="g_days" class="input" type="number" min="1" max="3650" value="30"></div>
                </div>
                <div class="form-actions"><button class="btn primary" type="submit">开通 / 续期</button></div>
                <div class="hint">沿用爱发电升级逻辑：已有未到期会员会在原到期日上叠加。</div>
                <div id="grantMsg" class="msg"></div>
              </form>
            </div>
          </div>
        </div>
      </section>

      <section id="tab-tokens" class="tab-panel">
        <div class="card">
          <div class="card-head"><h3>今日 Token 排行</h3><span class="muted" id="tokenDate" style="font-size:12px"></span></div>
          <div class="table-wrap">
            <table><thead><tr><th>QQ / user_id</th><th>input</th><th>output</th><th>total</th><th>calls</th></tr></thead><tbody id="tokens"></tbody></table>
          </div>
        </div>
      </section>

      <section id="tab-terms" class="tab-panel">
        <div class="card">
          <div class="card-head"><h3>用户条款记录</h3><span class="muted" id="termsMeta" style="font-size:12px"></span></div>
          <div class="table-wrap">
            <table><thead><tr><th>scope_id</th><th>状态</th><th>已提示</th><th>版本</th><th>操作</th></tr></thead><tbody id="terms"></tbody></table>
          </div>
        </div>
      </section>
    </main>
  </div>
</div>

<script>
const ADMIN_BASE = "__ADMIN_BASE__";
const $ = (id) => document.getElementById(id);
let token = sessionStorage.getItem('dlp_admin_token') || '';
let usersCache = [];

function setLoginStatus(msg, err) {
  const el = $('loginStatus');
  el.textContent = msg || '';
  el.className = 'status' + (err ? ' err' : '');
}
function setMsg(id, msg, err) {
  const el = $(id);
  el.textContent = msg || '';
  el.className = 'msg' + (err ? ' err' : (msg ? ' ok' : ''));
}
function esc(v) { return v === null || v === undefined ? '' : String(v); }
function badge(level) {
  const span = document.createElement('span');
  span.className = 'badge ' + (level || 'normal');
  span.textContent = level || 'normal';
  return span;
}

async function api(path, opts) {
  opts = opts || {};
  const headers = Object.assign({'Content-Type': 'application/json'}, opts.headers || {});
  if (token) headers['X-Admin-Token'] = token;
  const res = await fetch(ADMIN_BASE + path, Object.assign({}, opts, {headers}));
  let data = null;
  try { data = await res.json(); } catch (e) { data = null; }
  if (!res.ok || (data && data.ok === false)) {
    const msg = (data && (data.error || data.msg)) || ('HTTP ' + res.status);
    throw new Error(msg);
  }
  return data && Object.prototype.hasOwnProperty.call(data, 'data') ? data.data : data;
}

function showApp() {
  $('loginView').classList.add('hidden');
  $('appView').classList.remove('hidden');
}
function showLogin() {
  $('appView').classList.add('hidden');
  $('loginView').classList.remove('hidden');
}

async function connect() {
  token = $('token').value.trim();
  sessionStorage.setItem('dlp_admin_token', token);
  setLoginStatus('连接中…');
  try {
    await loadAll();
    setLoginStatus('');
    showApp();
  } catch (e) {
    setLoginStatus('连接失败：' + e.message, true);
  }
}
$('loginForm').addEventListener('submit', (e) => { e.preventDefault(); connect(); });
$('logout').addEventListener('click', () => {
  token = '';
  sessionStorage.removeItem('dlp_admin_token');
  $('token').value = '';
  showLogin();
});
$('refreshBtn').addEventListener('click', () => { loadAll().catch(e => setLoginStatus('刷新失败：' + e.message, true)); });

document.querySelectorAll('.nav-item').forEach(btn => {
  btn.addEventListener('click', () => {
    document.querySelectorAll('.nav-item').forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
    document.querySelectorAll('.tab-panel').forEach(p => p.classList.remove('active'));
    const tab = btn.dataset.tab;
    const panel = $('tab-' + tab);
    if (panel) panel.classList.add('active');
    $('pageTitle').textContent = btn.dataset.title || '';
    $('pageSub').textContent = tab === 'overview' ? 'DailyLimit Plus 管理台' :
      tab === 'users' ? 'VIP、额度覆盖与续期操作' :
      tab === 'tokens' ? '今日 token 使用排行' : '用户条款签署记录';
  });
});

async function loadAll() {
  await Promise.all([loadOverview(), loadUsers(), loadTokens(), loadTerms()]);
}

function statCard(label, value, sub) {
  const card = document.createElement('div');
  card.className = 'stat-card';
  const l = document.createElement('div'); l.className = 'stat-label'; l.textContent = label;
  const v = document.createElement('div'); v.className = 'stat-value'; v.textContent = value;
  const s = document.createElement('div'); s.className = 'stat-sub'; s.textContent = sub || '';
  card.appendChild(l); card.appendChild(v); card.appendChild(s);
  return card;
}

async function loadOverview() {
  const d = await api('/api/overview');
  const stats = $('stats'); stats.textContent = '';
  const byVip = d.admin.by_vip || {};
  stats.appendChild(statCard('用户总数', d.admin.users, 'plus_user 记录'));
  stats.appendChild(statCard('月度会员', byVip.monthly || 0, 'monthly'));
  stats.appendChild(statCard('季度会员', byVip.quarterly || 0, 'quarterly'));
  stats.appendChild(statCard('普通用户', byVip.normal || 0, 'normal'));
  stats.appendChild(statCard('条款记录', d.admin.terms, '已签 ' + (d.terms.signed || 0)));
  stats.appendChild(statCard('今日 Token', d.today_tokens.today_total, 'input ' + d.today_tokens.today_input + ' / output ' + d.today_tokens.today_output));

  const kv = $('systemInfo'); kv.textContent = '';
  const rows = [
    ['插件版本', d.plugin_version],
    ['数据库', d.db_path],
    ['等级额度', 'normal=' + d.levels.normal + ' · monthly=' + d.levels.monthly + ' · quarterly=' + d.levels.quarterly],
    ['服务器时间', d.now],
  ];
  for (const [k, v] of rows) {
    const dt = document.createElement('dt'); dt.textContent = k;
    const dd = document.createElement('dd'); dd.textContent = esc(v); dd.className = k === '数据库' ? 'mono' : '';
    kv.appendChild(dt); kv.appendChild(dd);
  }
}

function fillForm(u) {
  $('f_uid').value = u.user_id;
  $('f_level').value = u.vip_level || 'normal';
  $('f_expire').value = u.vip_expire || '';
  $('f_daily').value = u.daily_limit;
  $('f_override').value = (u.limit_override === null || u.limit_override === undefined) ? '' : u.limit_override;
  $('f_remaining').value = u.remaining;
  $('f_reset').value = u.last_reset || '';
  $('g_uid').value = u.user_id;
  setMsg('editMsg', '已载入 ' + u.user_id);
}

function cell(tr, text, cls) {
  const td = document.createElement('td');
  if (text instanceof Node) td.appendChild(text);
  else td.textContent = esc(text);
  if (cls) td.className = cls;
  tr.appendChild(td);
  return td;
}

async function loadUsers() {
  try {
    const d = await api('/api/users?q=' + encodeURIComponent($('q').value.trim()));
    usersCache = d.users || [];
    const tbody = $('users'); tbody.textContent = '';
    for (const u of usersCache) {
      const tr = document.createElement('tr');
      cell(tr, u.user_id);
      cell(tr, badge(u.vip_level));
      cell(tr, u.vip_expire || '—');
      cell(tr, u.daily_limit);
      cell(tr, (u.limit_override === null || u.limit_override === undefined) ? '—' : u.limit_override);
      cell(tr, u.remaining);
      cell(tr, u.last_reset || '—');
      const td = document.createElement('td');
      const btn = document.createElement('button'); btn.className = 'btn small'; btn.textContent = '编辑';
      btn.addEventListener('click', () => fillForm(u));
      td.appendChild(btn); tr.appendChild(td);
      tbody.appendChild(tr);
    }
    if (!usersCache.length) {
      const tr = document.createElement('tr');
      const td = document.createElement('td'); td.className = 'empty-row'; td.colSpan = 8; td.textContent = '（没有匹配的用户）';
      tr.appendChild(td); tbody.appendChild(tr);
    }
  } catch (e) { setLoginStatus('用户加载失败：' + e.message, true); }
}
let usersTimer = null;
function debounceUsers() { clearTimeout(usersTimer); usersTimer = setTimeout(loadUsers, 250); }

async function saveUser(ev) {
  ev.preventDefault();
  const payload = {
    user_id: $('f_uid').value.trim(),
    vip_level: $('f_level').value,
    vip_expire: $('f_expire').value.trim() || null,
    last_reset: $('f_reset').value.trim(),
  };
  if ($('f_daily').value !== '') payload.daily_limit = Number($('f_daily').value);
  if ($('f_remaining').value !== '') payload.remaining = Number($('f_remaining').value);
  payload.limit_override = $('f_override').value.trim() === '' ? null : Number($('f_override').value);
  try {
    const d = await api('/api/user/save', {method: 'POST', body: JSON.stringify(payload)});
    const u = d.user;
    setMsg('editMsg', '已保存：' + u.user_id + ' / ' + u.vip_level + ' / 到期 ' + (u.vip_expire || '—') + ' / 额度 ' + u.daily_limit + ' / 覆盖 ' + (u.limit_override === null ? '—' : u.limit_override) + ' / 剩余 ' + u.remaining);
    await loadUsers(); await loadOverview();
  } catch (e) { setMsg('editMsg', '保存失败：' + e.message, true); }
}
$('editForm').addEventListener('submit', saveUser);

async function grantVip(ev) {
  ev.preventDefault();
  const payload = {user_id: $('g_uid').value.trim(), level: $('g_level').value};
  if (payload.level !== 'normal') payload.days = Number($('g_days').value);
  try {
    const d = await api('/api/user/grant', {method: 'POST', body: JSON.stringify(payload)});
    const u = d.user;
    setMsg('grantMsg', '已处理：' + u.user_id + ' → ' + u.vip_level + '，到期 ' + (u.vip_expire || '—') + '，每日额度 ' + u.daily_limit);
    await loadUsers(); await loadOverview();
  } catch (e) { setMsg('grantMsg', '操作失败：' + e.message, true); }
}
$('grantForm').addEventListener('submit', grantVip);

$('deleteBtn').addEventListener('click', async () => {
  const uid = $('f_uid').value.trim();
  if (!uid) return;
  if (!confirm('确定删除 Plus 用户 ' + uid + ' 的记录吗？（订单历史保留）')) return;
  try {
    const d = await api('/api/user/delete', {method: 'POST', body: JSON.stringify({user_id: uid})});
    setMsg('editMsg', d.deleted ? '已删除 ' + uid : '没有这个用户：' + uid);
    await loadUsers(); await loadOverview();
  } catch (e) { setMsg('editMsg', '删除失败：' + e.message, true); }
});

async function loadTokens() {
  try {
    const d = await api('/api/tokens?scope=daily');
    $('tokenDate').textContent = d.key;
    const tbody = $('tokens'); tbody.textContent = '';
    for (const r of d.rows || []) {
      const tr = document.createElement('tr');
      cell(tr, r.user_id); cell(tr, r.input); cell(tr, r.output); cell(tr, r.total); cell(tr, r.calls);
      tbody.appendChild(tr);
    }
    if (!(d.rows || []).length) {
      const tr = document.createElement('tr');
      const td = document.createElement('td'); td.className = 'empty-row'; td.colSpan = 5; td.textContent = '（' + d.key + ' 暂无 token 记录）';
      tr.appendChild(td); tbody.appendChild(tr);
    }
  } catch (e) { setLoginStatus('token 加载失败：' + e.message, true); }
}

async function loadTerms() {
  try {
    const d = await api('/api/terms');
    $('termsMeta').textContent = 'revision ' + (d.revision || '—');
    const tbody = $('terms'); tbody.textContent = '';
    for (const [scope, rec] of Object.entries(d.terms || {})) {
      const tr = document.createElement('tr');
      cell(tr, scope);
      const st = document.createElement('span');
      st.className = 'badge ' + (rec.status === 'signed' ? 'signed' : 'empty');
      st.textContent = rec.status || '(空)';
      cell(tr, st);
      cell(tr, rec.prompted ? '是' : '否');
      cell(tr, rec.revision || '—');
      const td = document.createElement('td');
      const btn = document.createElement('button'); btn.className = 'btn danger small'; btn.textContent = '重置';
      btn.addEventListener('click', async () => {
        if (!confirm('重置条款记录 ' + scope + ' ?')) return;
        try {
          await api('/api/terms/reset', {method: 'POST', body: JSON.stringify({scope_id: scope})});
          await loadTerms(); await loadOverview();
        } catch (e) { setLoginStatus('重置失败：' + e.message, true); }
      });
      td.appendChild(btn); tr.appendChild(td);
      tbody.appendChild(tr);
    }
    if (!Object.keys(d.terms || {}).length) {
      const tr = document.createElement('tr');
      const td = document.createElement('td'); td.className = 'empty-row'; td.colSpan = 5; td.textContent = '（暂无记录）';
      tr.appendChild(td); tbody.appendChild(tr);
    }
  } catch (e) { setLoginStatus('条款加载失败：' + e.message, true); }
}

if (token) { $('token').value = token; connect(); }
</script>
</body>
</html>
"""
