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
    """处理 /admin 与 /admin/api/*；返回 (status, content_type, body)。"""
    method = method.upper()
    route = (path or "/").rstrip("/") or "/"

    if route == "/admin":
        if method != "GET":
            return _error(405, "Method Not Allowed")
        return 200, "text/html; charset=utf-8", ADMIN_HTML.encode("utf-8")

    if not route.startswith("/admin/api/"):
        return _error(404, "not found")

    denied = _authorize(plugin, headers)
    if denied is not None:
        return denied

    endpoint = route[len("/admin/api/") :]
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
<title>DailyLimit Plus 管理台</title>
<style>
:root{color-scheme:light dark;--fg:#1d1d1f;--muted:#666;--bg:#f5f5f7;--card:#fff;--line:#d9d9df;--accent:#3a6ff7;--danger:#c8362f}
@media (prefers-color-scheme:dark){:root{--fg:#e9e9ee;--muted:#9a9aa6;--bg:#151517;--card:#1f1f23;--line:#34343c;--accent:#7aa2ff}}
*{box-sizing:border-box}
body{margin:0;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;background:var(--bg);color:var(--fg);line-height:1.5}
header{background:var(--card);border-bottom:1px solid var(--line);padding:14px 20px;position:sticky;top:0;z-index:2}
h1{font-size:18px;margin:0 0 8px}
h2{font-size:15px;margin:0 0 10px}
h3{font-size:14px;margin:0 0 8px}
main{max-width:1100px;margin:0 auto;padding:16px 20px 40px}
section{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px;margin-bottom:14px}
.row{display:flex;gap:10px;align-items:center;flex-wrap:wrap}
input,select,button{font:inherit;padding:6px 8px;border:1px solid var(--line);border-radius:6px;background:var(--card);color:var(--fg)}
button{cursor:pointer}
button.primary{background:var(--accent);border-color:var(--accent);color:#fff}
button.danger{color:var(--danger)}
table{width:100%;border-collapse:collapse;font-size:13px}
th,td{padding:6px 8px;border-bottom:1px solid var(--line);text-align:left;vertical-align:middle}
th{color:var(--muted);font-weight:600}
.hint{font-size:12px;color:var(--muted);margin-top:6px}
.stat{display:inline-block;margin-right:18px}
.stat b{font-size:16px}
.mono{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:12px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:14px}
#status{font-size:13px;color:var(--muted)}
#status.err{color:var(--danger)}
.msg{font-size:13px;margin-top:6px}
table.wrap{display:block;overflow-x:auto;white-space:nowrap}
</style>
</head>
<body>
<header>
  <h1>DailyLimit Plus · SQLite 管理台</h1>
  <div class="row">
    <input id="token" type="password" placeholder="管理令牌 (web_server.admin_token)" style="min-width:260px">
    <button class="primary" id="connect">连接</button>
    <span id="status"></span>
  </div>
</header>
<main>
  <section id="overview"><span class="hint">输入令牌后加载…</span></section>

  <section>
    <h2>用户 / VIP（plus_user）</h2>
    <div class="row" style="margin-bottom:8px">
      <input id="q" placeholder="搜索 QQ / user_id" oninput="debounceUsers()">
      <button onclick="loadUsers()">刷新</button>
    </div>
    <table class="wrap"><thead><tr>
      <th>QQ</th><th>等级</th><th>到期</th><th>每日额度</th><th>上限覆盖</th><th>剩余</th><th>上次重置</th><th>操作</th>
    </tr></thead><tbody id="users"></tbody></table>
  </section>

  <section class="grid">
    <div>
      <h3>编辑用户（直接写 plus.sqlite3）</h3>
      <form id="editForm" onsubmit="saveUser(event)">
        <div class="row"><input id="f_uid" placeholder="QQ / user_id" required>
          <select id="f_level"><option value="normal">normal 普通</option><option value="monthly">monthly 月度</option><option value="quarterly">quarterly 季度</option></select></div>
        <div class="row" style="margin-top:6px">
          <label>到期 <input id="f_expire" placeholder="YYYY-MM-DD" style="width:120px"></label>
          <label>每日额度 <input id="f_daily" type="number" min="0" max="99999" style="width:100px"></label>
          <label>上限覆盖 <input id="f_override" type="number" min="0" max="99999" placeholder="留空=按等级" style="width:120px"></label>
          <label>剩余 <input id="f_remaining" type="number" min="0" max="99999" style="width:100px"></label>
        </div>
        <div class="row" style="margin-top:6px">
          <label>上次重置 <input id="f_reset" placeholder="YYYY-MM-DD" style="width:120px"></label>
          <button class="primary">保存</button>
          <button type="button" class="danger" onclick="deleteUser()">删除此用户</button>
        </div>
        <div class="hint">到期留空 = 不过期；normal 会清空到期。要让额度长期生效：改等级/到期，或填「上限覆盖」(优先于等级额度，留空恢复按等级)。daily_limit 会按等级/覆盖重算，remaining 可能被基准化。</div>
        <div id="editMsg" class="msg"></div>
      </form>
    </div>
    <div>
      <h3>赠送会员（自动续期）</h3>
      <form id="grantForm" onsubmit="grantVip(event)">
        <div class="row"><input id="g_uid" placeholder="QQ / user_id" required>
          <select id="g_level"><option value="monthly">月度 +30 天</option><option value="quarterly">季度 +90 天</option><option value="normal">降为普通</option></select></div>
        <div class="row" style="margin-top:6px">
          <label>天数 <input id="g_days" type="number" min="1" max="3650" value="30" style="width:100px"></label>
          <button class="primary">开通 / 续期</button>
        </div>
        <div class="hint">沿用爱发电升级逻辑：已有未到期会员会在原到期日上叠加；同时同步每日额度（若该用户设了上限覆盖，覆盖优先）。</div>
        <div id="grantMsg" class="msg"></div>
      </form>
    </div>
  </section>

  <section>
    <h2>今日 Token 排行（plus_token_daily）</h2>
    <table class="wrap"><thead><tr><th>QQ</th><th>input</th><th>output</th><th>total</th><th>calls</th></tr></thead><tbody id="tokens"></tbody></table>
  </section>

  <section>
    <h2>用户条款记录（plus_terms）</h2>
    <table class="wrap"><thead><tr><th>scope_id</th><th>状态</th><th>已提示</th><th>版本</th><th>操作</th></tr></thead><tbody id="terms"></tbody></table>
  </section>
</main>
<script>
const $ = (id) => document.getElementById(id);
let token = sessionStorage.getItem('dlp_admin_token') || '';
$('token').value = token;

function setStatus(msg, err) {
  const el = $('status');
  el.textContent = msg || '';
  el.className = err ? 'err' : '';
}
function setMsg(id, msg, err) {
  const el = $(id);
  el.textContent = msg || '';
  el.style.color = err ? 'var(--danger)' : '';
}

async function api(path, opts) {
  opts = opts || {};
  const headers = Object.assign({'Content-Type': 'application/json'}, opts.headers || {});
  if (token) headers['X-Admin-Token'] = token;
  const res = await fetch(path, Object.assign({}, opts, {headers}));
  let data = null;
  try { data = await res.json(); } catch (e) { data = null; }
  if (!res.ok || (data && data.ok === false)) {
    const msg = (data && data.error) || ('HTTP ' + res.status);
    throw new Error(msg);
  }
  return data && Object.prototype.hasOwnProperty.call(data, 'data') ? data.data : data;
}

function cell(tr, text, cls) {
  const td = document.createElement('td');
  td.textContent = text === null || text === undefined ? '' : String(text);
  if (cls) td.className = cls;
  tr.appendChild(td);
  return td;
}

async function connect() {
  token = $('token').value.trim();
  sessionStorage.setItem('dlp_admin_token', token);
  setStatus('连接中…');
  try {
    await loadAll();
    setStatus('已连接');
  } catch (e) {
    setStatus('失败：' + e.message, true);
  }
}
$('connect').addEventListener('click', connect);
$('token').addEventListener('keydown', (e) => { if (e.key === 'Enter') connect(); });

async function loadAll() {
  await Promise.all([loadOverview(), loadUsers(), loadTokens(), loadTerms()]);
}

async function loadOverview() {
  const d = await api('/admin/api/overview');
  const el = $('overview');
  el.textContent = '';
  const row = document.createElement('div');
  const item = (label, value) => {
    const s = document.createElement('span'); s.className = 'stat';
    const b = document.createElement('b'); b.textContent = value;
    s.appendChild(b); s.appendChild(document.createTextNode(' ' + label));
    row.appendChild(s);
  };
  const byVip = d.admin.by_vip || {};
  item('用户', d.admin.users);
  item('月度', byVip.monthly || 0);
  item('季度', byVip.quarterly || 0);
  item('普通', byVip.normal || 0);
  item('条款记录', d.admin.terms);
  item('今日 token', d.today_tokens.today_total);
  el.appendChild(row);
  const line = document.createElement('div');
  line.className = 'hint mono';
  line.textContent = '库: ' + d.db_path + ' · 版本 ' + d.plugin_version +
    ' · 等级额度 normal=' + d.levels.normal + ' monthly=' + d.levels.monthly +
    ' quarterly=' + d.levels.quarterly + ' · 服务器时间 ' + d.now;
  el.appendChild(line);
}

let usersCache = [];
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
async function loadUsers() {
  try {
    const d = await api('/admin/api/users?q=' + encodeURIComponent($('q').value.trim()));
    usersCache = d.users || [];
    const tbody = $('users');
    tbody.textContent = '';
    for (const u of usersCache) {
      const tr = document.createElement('tr');
      cell(tr, u.user_id); cell(tr, u.vip_level); cell(tr, u.vip_expire || '—');
      cell(tr, u.daily_limit);
      cell(tr, (u.limit_override === null || u.limit_override === undefined) ? '—' : u.limit_override);
      cell(tr, u.remaining); cell(tr, u.last_reset || '—');
      const td = document.createElement('td');
      const btn = document.createElement('button'); btn.textContent = '编辑';
      btn.addEventListener('click', () => fillForm(u));
      td.appendChild(btn); tr.appendChild(td);
      tbody.appendChild(tr);
    }
    if (!usersCache.length) {
      const tr = document.createElement('tr');
      const td = cell(tr, '（没有匹配的用户）'); td.colSpan = 8; tbody.appendChild(tr);
    }
  } catch (e) {
    setStatus('用户加载失败：' + e.message, true);
  }
}
let usersTimer = null;
function debounceUsers() {
  clearTimeout(usersTimer);
  usersTimer = setTimeout(loadUsers, 250);
}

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
    const d = await api('/admin/api/user/save', {method: 'POST', body: JSON.stringify(payload)});
    const u = d.user;
    setMsg('editMsg', '已保存：' + u.user_id + ' / ' + u.vip_level + ' / 到期 ' + (u.vip_expire || '—') + ' / 额度 ' + u.daily_limit + ' / 覆盖 ' + (u.limit_override === null ? '—' : u.limit_override) + ' / 剩余 ' + u.remaining);
    await loadUsers(); await loadOverview();
  } catch (e) { setMsg('editMsg', '保存失败：' + e.message, true); }
}

async function grantVip(ev) {
  ev.preventDefault();
  const payload = {user_id: $('g_uid').value.trim(), level: $('g_level').value};
  if (payload.level !== 'normal') payload.days = Number($('g_days').value);
  try {
    const d = await api('/admin/api/user/grant', {method: 'POST', body: JSON.stringify(payload)});
    const u = d.user;
    setMsg('grantMsg', '已处理：' + u.user_id + ' → ' + u.vip_level + '，到期 ' + (u.vip_expire || '—') + '，每日额度 ' + u.daily_limit);
    await loadUsers(); await loadOverview();
  } catch (e) { setMsg('grantMsg', '操作失败：' + e.message, true); }
}

async function deleteUser() {
  const uid = $('f_uid').value.trim();
  if (!uid) return;
  if (!confirm('确定删除 Plus 用户 ' + uid + ' 的记录吗？（订单历史保留）')) return;
  try {
    const d = await api('/admin/api/user/delete', {method: 'POST', body: JSON.stringify({user_id: uid})});
    setMsg('editMsg', d.deleted ? '已删除 ' + uid : '没有这个用户：' + uid);
    await loadUsers(); await loadOverview();
  } catch (e) { setMsg('editMsg', '删除失败：' + e.message, true); }
}

async function loadTokens() {
  try {
    const d = await api('/admin/api/tokens?scope=daily');
    const tbody = $('tokens'); tbody.textContent = '';
    for (const r of d.rows || []) {
      const tr = document.createElement('tr');
      cell(tr, r.user_id); cell(tr, r.input); cell(tr, r.output); cell(tr, r.total); cell(tr, r.calls);
      tbody.appendChild(tr);
    }
    if (!(d.rows || []).length) {
      const tr = document.createElement('tr');
      const td = cell(tr, '（' + d.key + ' 暂无 token 记录）'); td.colSpan = 5; tbody.appendChild(tr);
    }
  } catch (e) { setStatus('token 加载失败：' + e.message, true); }
}

async function loadTerms() {
  try {
    const d = await api('/admin/api/terms');
    const tbody = $('terms'); tbody.textContent = '';
    for (const [scope, rec] of Object.entries(d.terms || {})) {
      const tr = document.createElement('tr');
      cell(tr, scope); cell(tr, rec.status || '(空)'); cell(tr, rec.prompted ? '是' : '否'); cell(tr, rec.revision || '—');
      const td = document.createElement('td');
      const btn = document.createElement('button'); btn.textContent = '重置'; btn.className = 'danger';
      btn.addEventListener('click', async () => {
        if (!confirm('重置条款记录 ' + scope + ' ?')) return;
        try {
          await api('/admin/api/terms/reset', {method: 'POST', body: JSON.stringify({scope_id: scope})});
          await loadTerms(); await loadOverview();
        } catch (e) { setStatus('重置失败：' + e.message, true); }
      });
      td.appendChild(btn); tr.appendChild(td);
      tbody.appendChild(tr);
    }
    if (!Object.keys(d.terms || {}).length) {
      const tr = document.createElement('tr');
      const td = cell(tr, '（暂无记录）'); td.colSpan = 5; tbody.appendChild(tr);
    }
  } catch (e) { setStatus('条款加载失败：' + e.message, true); }
}

if (token) { connect(); }
</script>
</body>
</html>
"""
