"""Plus: 爱发电 Webhook + 管理台（仅标准库）。

v3 起不再提供旧的 Flask 管理面板，但保留与 v2 完全一致的 Webhook 契约：
- ``POST {webhook_path}`` -> ``{"ec": 200, "em": "ok", "data": {...}}``
  或业务失败 ``{"ec": 400, "em": "...", "data": {...}}``（HTTP 200）
- ``GET {webhook_path}/test`` -> ``{"ok": true, "msg": ...}``
- ``GET /admin`` 及 ``/admin/api/*``：SQLite 管理台（需要 ``web_server.admin_token``）
- 地址沿用 ``web_server.host`` / ``web_server.port``（默认 0.0.0.0:10245）
  与 ``afdian.webhook_path``（默认 /afdian_webhook）
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from astrbot.api import logger

from .admin_page import MAX_ADMIN_BODY, handle_admin_request, is_admin_route


class _ThreadingServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class AfdianWebhookServer:
    def __init__(self, plugin, host: str, port: int, path: str) -> None:
        self.plugin = plugin
        self.host = host
        self.port = int(port)
        self.path = path if path.startswith("/") else "/" + path
        self._server: _ThreadingServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def bound_port(self) -> int:
        if self._server is None:
            return self.port
        return int(self._server.server_address[1])

    def start(self) -> None:
        plugin = self.plugin
        webhook_path = self.path

        class Handler(BaseHTTPRequestHandler):
            server_version = "DailyLimitPlusWebhook/1.0"

            def log_message(self, fmt, *args):  # noqa: A003
                debug = getattr(logger, "debug", None)
                if callable(debug):
                    debug("[daily_limit_plus] webhook " + fmt, *args)

            def _json(self, payload: dict) -> None:
                data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self._security_headers()
                self.end_headers()
                self.wfile.write(data)

            def _raw(self, status: int, content_type: str, body: bytes) -> None:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self._security_headers()
                if content_type.startswith("text/html"):
                    self.send_header(
                        "Content-Security-Policy",
                        "default-src 'self'; script-src 'self' 'unsafe-inline'; "
                        "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
                        "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'",
                    )
                self.end_headers()
                self.wfile.write(body)

            def _security_headers(self) -> None:
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("X-Frame-Options", "DENY")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("Cache-Control", "no-store")

            def do_GET(self):  # noqa: N802
                parsed = urlsplit(self.path)
                path = parsed.path
                if path == webhook_path + "/test":
                    self._json({"ok": True, "msg": "afdian webhook endpoint ready"})
                elif is_admin_route(plugin, path):
                    status, ctype, body = handle_admin_request(
                        plugin,
                        "GET",
                        path,
                        parse_qs(parsed.query),
                        b"",
                        self.headers,
                    )
                    self._raw(status, ctype, body)
                else:
                    self._raw(
                        404,
                        "application/json; charset=utf-8",
                        b'{"ok":false,"msg":"not found"}',
                    )

            def do_POST(self):  # noqa: N802
                parsed = urlsplit(self.path)
                path = parsed.path
                if is_admin_route(plugin, path):
                    try:
                        length = int(self.headers.get("Content-Length") or 0)
                    except (TypeError, ValueError):
                        length = 0
                    if length > MAX_ADMIN_BODY:
                        self._raw(
                            413,
                            "application/json; charset=utf-8",
                            b'{"ok":false,"error":"request body too large"}',
                        )
                        return
                    raw = self.rfile.read(length) if length > 0 else b""
                    status, ctype, body = handle_admin_request(
                        plugin,
                        "POST",
                        path,
                        parse_qs(parsed.query),
                        raw,
                        self.headers,
                    )
                    self._raw(status, ctype, body)
                    return
                if path != webhook_path:
                    self._json({"ec": 404, "em": "not found", "data": {}})
                    return
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                except (TypeError, ValueError):
                    length = 0
                raw = self.rfile.read(length) if length > 0 else b""
                try:
                    payload = json.loads(raw.decode("utf-8")) if raw else {}
                except Exception:  # noqa: BLE001 - malformed body -> empty
                    payload = {}
                if not isinstance(payload, dict):
                    payload = {}
                try:
                    result = plugin.afdian_handler.handle_payload(payload)
                except Exception as exc:  # noqa: BLE001
                    result = {"ok": False, "reason": f"内部错误: {exc}"}
                if result.get("ok"):
                    self._json(
                        {
                            "ec": 200,
                            "em": "ok",
                            "data": result.get("data") or {},
                        }
                    )
                else:
                    self._json(
                        {
                            "ec": 400,
                            "em": result.get("reason") or "处理失败",
                            "data": result.get("data") or {},
                        }
                    )

        self._server = _ThreadingServer((self.host, self.port), Handler)
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            name="daily_limit_plus_afdian_webhook",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        server, thread = self._server, self._thread
        self._server = None
        self._thread = None
        if server is not None:
            try:
                server.shutdown()
                server.server_close()
            except Exception:  # noqa: BLE001
                pass
        if thread is not None and thread.is_alive():
            thread.join(timeout=3)
