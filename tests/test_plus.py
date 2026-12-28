"""Plus feature regressions: VIP quota, group whitelist, user terms,
token tracking, /my & /sponsor commands and Afdian active verification."""

from __future__ import annotations

import asyncio
import datetime
import json
import shutil
import unittest
import urllib.error
import urllib.request
from pathlib import Path

try:
    import aiosqlite  # noqa: F401

    HAS_AIOSQLITE = True
except ImportError:
    HAS_AIOSQLITE = False

from fake_astrbot import ProviderRequest
from helpers import FakeEvent, build_plugin, isolated_data_root, plugin_module

_storage = plugin_module("core.storage")
BucketKey = _storage.BucketKey

TEST_ROOT = Path(__file__).resolve().parents[1] / ".test_runtime"


def admin_event(user="1", text=""):
    return FakeEvent(user=user, admin=True, text=text)


def cycle_today() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d")


class FakeUsage:
    def __init__(self, input_other=0, input_cached=0, output=0):
        self.input_other = input_other
        self.input_cached = input_cached
        self.output = output


class FakeResponse:
    def __init__(self, usage):
        self.usage = usage


@unittest.skipUnless(HAS_AIOSQLITE, "aiosqlite is required for plugin flow tests")
class PlusCase(unittest.TestCase):
    def setUp(self):
        isolated_data_root(self._testMethodName)

    def tearDown(self):
        shutil.rmtree(TEST_ROOT, ignore_errors=True)


class TestVipQuota(PlusCase):
    def test_monthly_vip_raises_daily_limit(self):
        async def scenario():
            plugin = build_plugin(updates={"default_daily_limit": 2})
            plugin.config["vip"]["monthly_daily_limit"] = 3
            await plugin.initialize()
            await plugin.limit_migration_fresh(admin_event())
            plugin.vip_manager.upgrade_to_monthly("20")
            stopped = []
            for _ in range(4):
                event = FakeEvent(user="20")
                await plugin.on_llm_request(event, ProviderRequest("hi"))
                stopped.append(event.stopped)
            used = await plugin.store.bucket_used(
                BucketKey(cycle_today(), "private", "", "", "20")
            )
            await plugin.terminate()
            return stopped, used

        stopped, used = asyncio.run(scenario())
        self.assertEqual(stopped, [False, False, False, True])
        self.assertEqual(used, 3)

    def test_expired_vip_falls_back_to_normal_limit(self):
        async def scenario():
            plugin = build_plugin(updates={"default_daily_limit": 2})
            plugin.config["vip"]["monthly_daily_limit"] = 3
            plugin.vip_manager.store.update_user(
                "20",
                {
                    "vip_level": "monthly",
                    "vip_expire": "2000-01-01",
                },
            )
            limit = plugin.vip_manager.get_user_limit("20")
            info = plugin.vip_manager.describe_user("20")
            return limit, info

        limit, info = asyncio.run(scenario())
        self.assertEqual(limit, 2)
        self.assertEqual(info["vip_level"], "normal")


class TestUnlimitedGroup(PlusCase):
    def test_whitelisted_group_never_counts(self):
        async def scenario():
            plugin = build_plugin(updates={"default_daily_limit": 1})
            plugin.config["vip"]["unlimited_group_ids"] = ["300"]
            await plugin.initialize()
            await plugin.limit_migration_fresh(admin_event())
            events = []
            for _ in range(4):
                event = FakeEvent(user="20", group_id="300")
                await plugin.on_llm_request(event, ProviderRequest("hi"))
                events.append(event)
            used = await plugin.store.bucket_used(
                BucketKey(cycle_today(), "shared", "", "300", "")
            )
            other = FakeEvent(user="20", group_id="400")
            await plugin.on_llm_request(other, ProviderRequest("hi"))
            await plugin.terminate()
            return events, used, other

        events, used, other = asyncio.run(scenario())
        self.assertTrue(all(not e.stopped for e in events))
        self.assertEqual(used, 0)
        # 白名单外群仍受限：默认 1 次，第一次用完后应被拦截
        self.assertFalse(other.stopped)


class TestUserTerms(PlusCase):
    def test_terms_block_accept_then_allow(self):
        async def scenario():
            plugin = build_plugin(updates={"default_daily_limit": 5})
            plugin.config["user_terms"]["enabled"] = True
            await plugin.initialize()
            await plugin.limit_migration_fresh(admin_event())

            first = FakeEvent(user="20", text="你好")
            await plugin.on_llm_request(first, ProviderRequest("你好"))

            accept_phrase = plugin.user_terms.accept_phrase()
            second = FakeEvent(user="20", text=accept_phrase)
            await plugin.on_llm_request(second, ProviderRequest(accept_phrase))

            third = FakeEvent(user="20", text="你好")
            await plugin.on_llm_request(third, ProviderRequest("你好"))

            used = await plugin.store.bucket_used(
                BucketKey(cycle_today(), "private", "", "", "20")
            )
            await plugin.terminate()
            return first, second, third, used

        first, second, third, used = asyncio.run(scenario())
        self.assertTrue(first.stopped)
        self.assertTrue(any("条款" in text for text in first.sent))
        self.assertTrue(second.stopped)
        self.assertTrue(any("已记录" in text for text in second.sent))
        self.assertFalse(third.stopped)
        self.assertEqual(used, 1)


class TestTokenAndCommands(PlusCase):
    def test_token_tracker_records_response_usage(self):
        async def scenario():
            plugin = build_plugin()
            await plugin.initialize()
            await plugin.limit_migration_fresh(admin_event())
            event = FakeEvent(user="20")
            await plugin.on_llm_response(
                event, FakeResponse(FakeUsage(input_other=100, input_cached=20, output=30))
            )
            today = plugin.token_tracker.get_today("20")
            await plugin.terminate()
            return today

        today = asyncio.run(scenario())
        self.assertEqual(today["input"], 120)
        self.assertEqual(today["output"], 30)
        self.assertEqual(today["total"], 150)
        self.assertEqual(today["calls"], 1)

    def test_my_command_shows_vip_and_token(self):
        async def scenario():
            plugin = build_plugin(updates={"default_daily_limit": 2})
            plugin.config["afdian"]["enabled"] = False
            plugin.config["afdian"]["sponsor_url"] = "https://afdian.com/@test"
            await plugin.initialize()
            await plugin.limit_migration_fresh(admin_event())
            await plugin.on_llm_response(
                FakeEvent(user="20"), FakeResponse(FakeUsage(input_other=10, output=5))
            )
            event = FakeEvent(user="20")
            await plugin.my_status(event)
            await plugin.terminate()
            return event.result or ""

        text = asyncio.run(scenario())
        self.assertIn("普通用户", text)
        self.assertIn("今日 token", text)
        self.assertIn("/sponsor", text)

    def test_sponsor_command_builds_qq_bound_links(self):
        async def scenario():
            plugin = build_plugin()
            plugin.config["afdian"].update(
                {
                    "enabled": True,
                    "sponsor_url": "https://afdian.com/@test",
                    "monthly_url": "https://afdian.com/order/create?plan_id=abc",
                    "quarterly_url": "https://afdian.com/order/create?plan_id=def",
                    "monthly_sku_id": "sku1",
                }
            )
            event = FakeEvent(user="20")
            await plugin.sponsor_info(event)
            return event.result or ""

        text = asyncio.run(scenario())
        self.assertIn("https://afdian.com/order/create?plan_id=abc", text)
        self.assertIn("20", text)


class TestAfdianActiveVerify(PlusCase):
    def test_exceeded_triggers_afdian_verify_and_retries_admit(self):
        async def scenario():
            plugin = build_plugin(updates={"default_daily_limit": 1})
            plugin.config["vip"]["monthly_daily_limit"] = 5
            plugin.config["afdian"]["enabled"] = True
            await plugin.initialize()
            await plugin.limit_migration_fresh(admin_event())

            calls = {"verify": 0}

            async def fake_verify(qq, force=False, cache_seconds=None):
                calls["verify"] += 1
                plugin.vip_manager.upgrade_to_monthly(qq)
                return {"checked": True, "upgraded": True, "new_orders": 1, "reason": "ok"}

            plugin.afdian_handler.verify_user_payment = fake_verify

            first = FakeEvent(user="20")
            await plugin.on_llm_request(first, ProviderRequest("hi"))
            second = FakeEvent(user="20")
            await plugin.on_llm_request(second, ProviderRequest("hi"))
            used = await plugin.store.bucket_used(
                BucketKey(cycle_today(), "private", "", "", "20")
            )
            await plugin.terminate()
            return first, second, used, calls

        first, second, used, calls = asyncio.run(scenario())
        self.assertFalse(first.stopped)
        self.assertFalse(second.stopped)
        self.assertEqual(used, 2)
        self.assertGreaterEqual(calls["verify"], 1)


class TestAfdianWebhookServer(PlusCase):
    def test_webhook_keeps_v2_contract_and_upgrades(self):
        async def scenario():
            plugin = build_plugin()
            plugin.config["afdian"].update(
                {
                    "enabled": True,
                    "monthly_plan_id": "plan_m",
                    "quarterly_plan_id": "plan_q",
                    "webhook_path": "/afdian_webhook",
                    "webhook_token": "",
                }
            )
            plugin.config["web_server"] = {"host": "127.0.0.1", "port": 0}
            await plugin.initialize()
            await plugin.limit_migration_fresh(admin_event())
            port = plugin._webhook_server.bound_port
            base = f"http://127.0.0.1:{port}/afdian_webhook"

            def _get(url):
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                with opener.open(url, timeout=5) as r:
                    return json.loads(r.read().decode("utf-8"))

            def _post(url, payload):
                req = urllib.request.Request(
                    url,
                    data=json.dumps(payload).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                with opener.open(req, timeout=5) as r:
                    return json.loads(r.read().decode("utf-8"))

            probe = await asyncio.to_thread(_get, base + "/test")
            bad = await asyncio.to_thread(_post, base, {"data": {"order": {"status": 2}}})
            good = await asyncio.to_thread(
                _post,
                base,
                {
                    "data": {
                        "type": "order",
                        "order": {
                            "out_trade_no": "order-1",
                            "plan_id": "plan_m",
                            "remark": "qq=20",
                            "status": 2,
                        },
                    }
                },
            )
            level = plugin.vip_manager.describe_user("20")["vip_level"]
            await plugin.terminate()
            return probe, bad, good, level

        probe, bad, good, level = asyncio.run(scenario())
        self.assertTrue(probe.get("ok"))
        self.assertEqual(bad.get("ec"), 400)
        self.assertEqual(good.get("ec"), 200)
        self.assertEqual(good.get("em"), "ok")
        self.assertEqual(good.get("data", {}).get("vip_level"), "monthly")
        self.assertEqual(level, "monthly")


class TestPlusSqliteStorage(PlusCase):
    def test_vip_token_terms_persist_in_sqlite_not_json(self):
        import sqlite3

        async def scenario():
            plugin = build_plugin(updates={"default_daily_limit": 2})
            plugin.config["vip"]["monthly_daily_limit"] = 3
            plugin.config["user_terms"]["enabled"] = True
            await plugin.initialize()
            await plugin.limit_migration_fresh(admin_event())
            plugin.vip_manager.upgrade_to_monthly("20")
            await plugin.on_llm_response(
                FakeEvent(user="20"),
                FakeResponse(FakeUsage(input_other=10, output=5)),
            )
            phrase = plugin.user_terms.accept_phrase()
            first = FakeEvent(user="20", text="hi")
            await plugin.on_llm_request(first, ProviderRequest("hi"))
            second = FakeEvent(user="20", text=phrase)
            await plugin.on_llm_request(second, ProviderRequest(phrase))
            data_dir = plugin._data_dir
            await plugin.terminate()
            return data_dir

        data_dir = asyncio.run(scenario())
        db = sqlite3.connect(str(data_dir / "plus.sqlite3"))
        try:
            vip = db.execute(
                "SELECT vip_level FROM plus_user WHERE user_id = '20'"
            ).fetchone()
            tok = db.execute(
                "SELECT input, output, total, calls FROM plus_token_daily WHERE user_id = '20'"
            ).fetchone()
            terms = db.execute(
                "SELECT status FROM plus_terms WHERE scope_id = 'user:20'"
            ).fetchone()
        finally:
            db.close()
        self.assertEqual(vip[0], "monthly")
        self.assertEqual(tuple(tok), (10, 5, 15, 1))
        self.assertEqual(terms[0], "accepted")
        self.assertFalse((data_dir / "user_data.json").exists())
        self.assertFalse((data_dir / "token_stats.json").exists())
        self.assertFalse((data_dir / "user_terms.json").exists())
        # 上游额度库与 Plus 库分开：机关表不在 dailylimit.sqlite3 里
        quota_db = sqlite3.connect(str(data_dir / "dailylimit.sqlite3"))
        try:
            tables = {
                row[0]
                for row in quota_db.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
        finally:
            quota_db.close()
        self.assertNotIn("plus_user", tables)
        self.assertNotIn("plus_token_daily", tables)


    def test_plus2_same_db_tables_move_to_separate_db(self):
        Today = datetime.date.today()
        today = Today.strftime("%Y-%m-%d")
        month = Today.strftime("%Y-%m")

        async def scenario():
            plugin = build_plugin(updates={"default_daily_limit": 2})
            data_dir = plugin._data_dir
            old_store_cls = plugin_module("core.plus_store").PlusStore
            old = old_store_cls(plugin, data_dir / "dailylimit.sqlite3")
            old.open()
            old.upsert_user(
                "20",
                {
                    "daily_limit": 3,
                    "remaining": 3,
                    "last_reset": today,
                    "vip_level": "monthly",
                    "vip_expire": "2099-01-01",
                },
            )
            old.add_processed_order("20", "order-old")
            old.token_add("20", today, month, 5, 3, 1)
            old.terms_put(
                "user:20", {"status": "accepted", "prompted": True, "revision": "x"}
            )
            old.meta_set("legacy_user_json", "1")
            old.close()
            # 旧库已导入过 JSON：就算 JSON 改了也不该再导进来
            (data_dir / "user_data.json").write_text(
                json.dumps(
                    {
                        "20": {
                            "daily_limit": 2,
                            "remaining": 2,
                            "last_reset": today,
                            "vip_level": "normal",
                            "vip_expire": None,
                            "processed_orders": [],
                        }
                    }
                ),
                encoding="utf-8",
            )
            plugin.config["vip"]["monthly_daily_limit"] = 3
            await plugin.initialize()
            await plugin.limit_migration_fresh(admin_event())
            result = {
                "vip": plugin.vip_manager.describe_user("20")["vip_level"],
                "order": plugin.vip_manager.store.is_order_processed("20", "order-old"),
                "today": plugin.token_tracker.get_today("20"),
                "term": plugin.user_terms.describe("user:20"),
            }
            await plugin.terminate()
            return result

        result = asyncio.run(scenario())
        self.assertEqual(result["vip"], "monthly")
        self.assertTrue(result["order"])
        self.assertEqual(result["today"]["input"], 5)
        self.assertEqual(result["today"]["calls"], 1)

    def test_legacy_json_imported_into_sqlite_once(self):
        async def scenario():
            plugin = build_plugin(updates={"default_daily_limit": 2})
            plugin.config["vip"]["monthly_daily_limit"] = 3
            data_dir = plugin._data_dir
            today = datetime.date.today().strftime("%Y-%m-%d")
            month = datetime.date.today().strftime("%Y-%m")
            (data_dir / "user_data.json").write_text(
                json.dumps(
                    {
                        "20": {
                            "daily_limit": 3,
                            "remaining": 3,
                            "last_reset": today,
                            "vip_level": "monthly",
                            "vip_expire": "2099-01-01",
                            "processed_orders": ["order-old"],
                        },
                        "__counters__": {"legacy": {}},
                    }
                ),
                encoding="utf-8",
            )
            (data_dir / "token_stats.json").write_text(
                json.dumps(
                    {
                        "users": {
                            "20": {
                                "daily": {
                                    today: {"input": 100, "output": 20, "total": 120, "calls": 2}
                                },
                                "monthly": {
                                    month: {"input": 100, "output": 20, "total": 120, "calls": 2}
                                },
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            (data_dir / "user_terms.json").write_text(
                json.dumps(
                    {
                        "revision": plugin.user_terms.revision(),
                        "records": {
                            "user:20": {
                                "status": "accepted",
                                "prompted": True,
                                "revision": plugin.user_terms.revision(),
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            await plugin.initialize()
            await plugin.limit_migration_fresh(admin_event())
            first = {
                "vip": plugin.vip_manager.describe_user("20")["vip_level"],
                "order": plugin.vip_manager.store.is_order_processed("20", "order-old"),
                "today": plugin.token_tracker.get_today("20"),
                "term": plugin.user_terms.describe("user:20"),
            }
            await plugin.terminate()

            # 第二次启动：旧 JSON 被改过也不应再次导入（meta 标记）
            (data_dir / "user_data.json").write_text(
                json.dumps(
                    {
                        "20": {
                            "daily_limit": 2,
                            "remaining": 2,
                            "last_reset": today,
                            "vip_level": "normal",
                            "vip_expire": None,
                            "processed_orders": [],
                        }
                    }
                ),
                encoding="utf-8",
            )
            (data_dir / "token_stats.json").write_text(
                json.dumps(
                    {"users": {"20": {"daily": {today: {"input": 999, "output": 0, "total": 999, "calls": 9}}}}}
                ),
                encoding="utf-8",
            )
            plugin2 = build_plugin(updates={"default_daily_limit": 2})
            plugin2.config["vip"]["monthly_daily_limit"] = 3
            await plugin2.initialize()
            second = {
                "vip": plugin2.vip_manager.describe_user("20")["vip_level"],
                "today": plugin2.token_tracker.get_today("20"),
            }
            await plugin2.terminate()
            return first, second

        first, second = asyncio.run(scenario())
        self.assertEqual(first["vip"], "monthly")
        self.assertTrue(first["order"])
        self.assertEqual(first["today"]["input"], 100)
        self.assertEqual(first["today"]["calls"], 2)
        self.assertTrue(first["term"]["signed"])
        self.assertEqual(second["vip"], "monthly")
        self.assertEqual(second["today"]["input"], 100)


def _admin_http(port, method, path, payload=None, token=None):
    """Call the plugin's HTTP server on 127.0.0.1 (no proxy)."""
    headers = {"Content-Type": "application/json"}
    if token:
        headers["X-Admin-Token"] = token
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", data=data, headers=headers, method=method
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=5) as resp:
            body = resp.read().decode("utf-8")
            try:
                return resp.status, json.loads(body)
            except ValueError:
                return resp.status, body
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8")
        try:
            return exc.code, json.loads(body)
        except ValueError:
            return exc.code, body


class TestAdminPage(PlusCase):
    def test_admin_api_requires_token_and_edits_vip(self):
        async def scenario():
            plugin = build_plugin()
            plugin.config["afdian"]["enabled"] = True
            plugin.config["web_server"] = {
                "host": "127.0.0.1",
                "port": 0,
                "admin_token": "tok-123",
            }
            await plugin.initialize()
            await plugin.limit_migration_fresh(admin_event())
            port = plugin._webhook_server.bound_port

            html_status, html = await asyncio.to_thread(
                _admin_http, port, "GET", "/admin"
            )
            no_auth, _ = await asyncio.to_thread(
                _admin_http, port, "GET", "/admin/api/overview"
            )
            bad_auth, _ = await asyncio.to_thread(
                _admin_http, port, "GET", "/admin/api/overview", None, "wrong"
            )
            grant_status, grant = await asyncio.to_thread(
                _admin_http,
                port,
                "POST",
                "/admin/api/user/grant",
                {"user_id": "20", "level": "monthly", "days": 30},
                "tok-123",
            )
            save_status, saved = await asyncio.to_thread(
                _admin_http,
                port,
                "POST",
                "/admin/api/user/save",
                {
                    "user_id": "20",
                    "vip_level": "quarterly",
                    "vip_expire": "2099-01-01",
                    "daily_limit": 7,
                    "limit_override": 8,
                    "remaining": 3,
                    "last_reset": "2026-12-28",
                },
                "tok-123",
            )
            users_status, users = await asyncio.to_thread(
                _admin_http, port, "GET", "/admin/api/users?q=20", None, "tok-123"
            )
            overview_status, overview = await asyncio.to_thread(
                _admin_http, port, "GET", "/admin/api/overview", None, "tok-123"
            )
            row = plugin.plus_store.get_user("20")
            await plugin.terminate()
            return {
                "html_status": html_status,
                "html": html,
                "no_auth": no_auth,
                "bad_auth": bad_auth,
                "grant_status": grant_status,
                "grant": grant,
                "save_status": save_status,
                "saved": saved,
                "users_status": users_status,
                "users": users,
                "overview_status": overview_status,
                "overview": overview,
                "row": row,
            }

        r = asyncio.run(scenario())
        self.assertEqual(r["html_status"], 200)
        self.assertIn("Daily Limit Plus", r["html"])
        self.assertIn("管理台", r["html"])
        self.assertEqual(r["no_auth"], 401)
        self.assertEqual(r["bad_auth"], 403)
        self.assertEqual(r["grant_status"], 200)
        self.assertEqual(r["grant"]["data"]["user"]["vip_level"], "monthly")
        self.assertEqual(r["save_status"], 200)
        self.assertEqual(r["saved"]["data"]["user"]["vip_level"], "quarterly")
        self.assertEqual(r["row"]["vip_level"], "quarterly")
        self.assertEqual(r["row"]["vip_expire"], "2099-01-01")
        self.assertEqual(r["row"]["daily_limit"], 7)
        self.assertEqual(r["row"]["limit_override"], 8)
        self.assertEqual(r["row"]["remaining"], 3)
        self.assertEqual(r["users_status"], 200)
        self.assertEqual(r["users"]["data"]["users"][0]["user_id"], "20")
        self.assertEqual(r["overview_status"], 200)
        self.assertEqual(
            r["overview"]["data"]["admin"]["by_vip"].get("quarterly"), 1
        )

    def test_admin_path_is_configurable_and_old_path_hidden(self):
        async def scenario():
            plugin = build_plugin()
            plugin.config["afdian"]["enabled"] = True
            plugin.config["web_server"] = {
                "host": "127.0.0.1",
                "port": 0,
                "admin_token": "tok-123",
                "admin_path": "/dlp-test-secret",
            }
            await plugin.initialize()
            await plugin.limit_migration_fresh(admin_event())
            port = plugin._webhook_server.bound_port
            old_status, _ = await asyncio.to_thread(
                _admin_http, port, "GET", "/admin"
            )
            html_status, html = await asyncio.to_thread(
                _admin_http, port, "GET", "/dlp-test-secret"
            )
            api_status, api_body = await asyncio.to_thread(
                _admin_http,
                port,
                "GET",
                "/dlp-test-secret/api/overview",
                None,
                "tok-123",
            )
            old_api_status, _ = await asyncio.to_thread(
                _admin_http,
                port,
                "GET",
                "/admin/api/overview",
                None,
                "tok-123",
            )
            await plugin.terminate()
            return old_status, html_status, html, api_status, api_body, old_api_status

        old_status, html_status, html, api_status, api_body, old_api_status = asyncio.run(
            scenario()
        )
        self.assertEqual(old_status, 404)
        self.assertEqual(html_status, 200)
        self.assertIn('const ADMIN_BASE = "/dlp-test-secret"', html)
        self.assertEqual(api_status, 200)
        self.assertTrue(api_body["ok"])
        self.assertEqual(old_api_status, 404)

    def test_admin_api_disabled_without_token_config(self):
        async def scenario():
            plugin = build_plugin()
            plugin.config["afdian"]["enabled"] = True
            plugin.config["web_server"] = {
                "host": "127.0.0.1",
                "port": 0,
                "admin_token": "",
            }
            await plugin.initialize()
            await plugin.limit_migration_fresh(admin_event())
            port = plugin._webhook_server.bound_port
            status, body = await asyncio.to_thread(
                _admin_http, port, "GET", "/admin/api/overview", None, "anything"
            )
            await plugin.terminate()
            return status, body

        status, body = asyncio.run(scenario())
        self.assertEqual(status, 503)
        self.assertFalse(body["ok"])


class TestLimitOverride(PlusCase):
    def test_override_wins_over_level_and_old_db_column_added(self):
        import sqlite3

        async def scenario():
            # 先造一个 plus.3 旧结构的 plus.sqlite3（plus_user 无 limit_override）
            plugin = build_plugin(updates={"default_daily_limit": 2})
            plugin.config["vip"]["monthly_daily_limit"] = 3
            db_path = plugin._data_dir / "plus.sqlite3"
            db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                "CREATE TABLE plus_user ("
                "user_id TEXT PRIMARY KEY, daily_limit INTEGER NOT NULL DEFAULT 0, "
                "remaining INTEGER NOT NULL DEFAULT 0, last_reset TEXT NOT NULL DEFAULT '', "
                "vip_level TEXT NOT NULL DEFAULT 'normal', vip_expire TEXT)"
            )
            conn.execute(
                "INSERT INTO plus_user VALUES ('77', 2, 2, '2026-12-28', 'normal', NULL)"
            )
            conn.commit()
            conn.close()

            await plugin.initialize()
            await plugin.limit_migration_fresh(admin_event())
            old_row = plugin.plus_store.get_user("77")
            plugin.plus_store.update_user(
                "30", {"vip_level": "monthly", "limit_override": 1}
            )
            events = [FakeEvent(user="30"), FakeEvent(user="30")]
            for event in events:
                await plugin.on_llm_request(event, ProviderRequest("hi"))
            after = plugin.plus_store.get_user("30")
            await plugin.terminate()
            return old_row, [e.stopped for e in events], after

        old_row, stopped, after = asyncio.run(scenario())
        self.assertIsNone(old_row["limit_override"])
        self.assertEqual(stopped, [False, True])
        self.assertEqual(after["daily_limit"], 1)
        self.assertEqual(after["limit_override"], 1)


class TestTermsScopeByEventType(PlusCase):
    def test_group_and_private_scope_detection(self):
        from fake_astrbot import MessageType

        class PrivateWithStrayGroupId(FakeEvent):
            def get_message_type(self):
                return MessageType.PRIVATE_MESSAGE

            def get_group_id(self):
                return "999"

        async def scenario():
            plugin = build_plugin()
            plugin.config["user_terms"]["enabled"] = True
            await plugin.initialize()
            await plugin.limit_migration_fresh(admin_event())

            group_event = FakeEvent(user="20", group_id="123", text="hi")
            await plugin.on_llm_request(group_event, ProviderRequest("hi"))
            private_event = PrivateWithStrayGroupId(
                user="20", group_id="999", text="hi"
            )
            await plugin.on_llm_request(private_event, ProviderRequest("hi"))
            records = plugin.plus_store.terms_all()
            await plugin.terminate()
            return group_event, private_event, records

        group_event, private_event, records = asyncio.run(scenario())
        self.assertIn("group:123", records)
        self.assertIn("user:20", records)
        self.assertNotIn("group:999", records)
        self.assertTrue(any("群组 123" in t for t in group_event.sent))
        self.assertTrue(any("用户 20" in t for t in private_event.sent))


if __name__ == "__main__":
    unittest.main()
