"""
Plus 版: 单用户 token 消耗跟踪

数据存在与额度计数同一个 SQLite 库（``dailylimit.sqlite3``，见
``core/plus_store.py``）的 ``plus_token_daily`` / ``plus_token_monthly`` 表。

每个用户每天一行、每月一行，字段: input / output / total / calls。
调用 ``record()`` 时用 SQL 原子累加（不再整份 JSON 重写）。
"""

from __future__ import annotations

import datetime
from typing import Any


class TokenTracker:
    """单用户 token 跟踪器（SQLite 持久化，线程安全由 PlusStore 保证）"""

    def __init__(self, plugin, store):
        self.plugin = plugin
        self.logger = plugin.logger if hasattr(plugin, "logger") else None
        self.store = store

    # ------------------------------------------------------------------ #
    # 公开 API
    # ------------------------------------------------------------------ #
    def record(
        self,
        user_id: str,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        cached_tokens: int = 0,
    ) -> None:
        """记录一次 LLM 调用的 token 消耗（单用户维度）"""
        if not user_id:
            return
        try:
            input_total = int(prompt_tokens) + int(cached_tokens)
            output_total = int(completion_tokens)
        except (TypeError, ValueError):
            return
        if input_total < 0:
            input_total = 0
        if output_total < 0:
            output_total = 0

        today = datetime.date.today()
        self.store.token_add(
            str(user_id),
            today.strftime("%Y-%m-%d"),
            today.strftime("%Y-%m"),
            input_total,
            output_total,
            calls=1,
        )

    def get_today(self, user_id: str) -> dict[str, int]:
        """取今日 token,缺失字段返回 0(必须是 %Y-%m-%d,不是月份)"""
        return self.store.token_get(
            str(user_id),
            "daily",
            datetime.date.today().strftime("%Y-%m-%d"),
        )

    def get_month(self, user_id: str) -> dict[str, int]:
        """取本月 token,缺失字段返回 0"""
        return self.store.token_get(
            str(user_id),
            "monthly",
            datetime.date.today().strftime("%Y-%m"),
        )

    def reset_user(self, user_id: str) -> bool:
        """重置某用户所有 token 记录(管理员命令)"""
        return self.store.token_reset_user(str(user_id))

    def stats_summary(self) -> dict[str, Any]:
        """全局统计概览"""
        return self.store.token_summary(datetime.date.today().strftime("%Y-%m-%d"))
