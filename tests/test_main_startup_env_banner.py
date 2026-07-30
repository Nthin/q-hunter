"""单元测试：`_log_startup_env_banner`（差距报告 §2.1 运维自动化）。

运维 SOP：prod 启动时由 `_enforce_prod_llm_requirement` 硬阻断；
dev / staging 启动时由 `_log_startup_env_banner` 在第一行打印关键
env 汇总，WARN 级别提示 LLM 未配置。运维只需扫日志即可确认 .env 是否就位。
"""

from __future__ import annotations

import logging
from unittest.mock import patch

from app.main import _log_startup_env_banner


class _FakeSettings:
    def __init__(
        self,
        *,
        env: str = "dev",
        llm_enabled: bool = True,
        llm_provider_type: str = "openai",
        llm_model: str = "gpt-4o-mini",
        llm_call_budget_per_run: int = 200,
        llm_api_key: str | None = "sk-test",
        northbound_provider_chain: str = "xueqiu,akshare",
        gmtrade_bridge_base_url: str = "http://127.0.0.1:47001",
        stockdb_enabled: bool = False,
        stockdb_daily_fallback_enabled: bool = False,
        stockdb_share_info_enabled: bool = False,
        stockdb_minute_fallback_enabled: bool = False,
        stockdb_minute_write_enabled: bool = False,
    ) -> None:
        self.env = env
        self.llm_enabled = llm_enabled
        self.llm_provider_type = llm_provider_type
        self.llm_model = llm_model
        self.llm_call_budget_per_run = llm_call_budget_per_run
        self.llm_api_key = llm_api_key
        self.northbound_provider_chain = northbound_provider_chain
        self.gmtrade_bridge_base_url = gmtrade_bridge_base_url
        self.stockdb_enabled = stockdb_enabled
        self.stockdb_daily_fallback_enabled = stockdb_daily_fallback_enabled
        self.stockdb_share_info_enabled = stockdb_share_info_enabled
        self.stockdb_minute_fallback_enabled = stockdb_minute_fallback_enabled
        self.stockdb_minute_write_enabled = stockdb_minute_write_enabled


def _patch_settings(s):
    return patch("app.core.config.settings", s)


class TestStartupBanner:
    def test_llm_enabled_logs_info(self, caplog):
        s = _FakeSettings(env="dev", llm_enabled=True)
        with caplog.at_level(logging.INFO, logger="app.startup"):
            with _patch_settings(s):
                _log_startup_env_banner()
        records = [r for r in caplog.records if r.name == "app.startup"]
        assert len(records) == 1
        assert records[0].levelno == logging.INFO
        msg = records[0].getMessage()
        assert "env=dev" in msg
        assert "llm=enabled" in msg
        assert "xueqiu,akshare" in msg
        assert "47001" in msg

    def test_llm_disabled_logs_warning(self, caplog):
        s = _FakeSettings(env="dev", llm_enabled=False, llm_provider_type="disabled")
        with caplog.at_level(logging.WARNING, logger="app.startup"):
            with _patch_settings(s):
                _log_startup_env_banner()
        records = [r for r in caplog.records if r.name == "app.startup"]
        assert len(records) == 1
        assert records[0].levelno == logging.WARNING
        msg = records[0].getMessage()
        assert "llm=DISABLED" in msg
        assert "llm_disabled_keyword" in msg  # 指引到 score_method 审计字段
        assert "§2.1 c" in msg

    def test_banner_contains_budget_and_model(self, caplog):
        s = _FakeSettings(
            env="staging",
            llm_enabled=True,
            llm_model="gpt-5",
            llm_call_budget_per_run=400,
        )
        with caplog.at_level(logging.INFO, logger="app.startup"):
            with _patch_settings(s):
                _log_startup_env_banner()
        msg = caplog.records[-1].getMessage()
        assert "gpt-5" in msg
        assert "budget_per_run=400" in msg
        assert "env=staging" in msg
