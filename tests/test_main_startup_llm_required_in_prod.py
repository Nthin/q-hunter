"""单元测试：Phase c（差距报告 §2.1 c）生产环境 LLM 强制校验。

- env="prod" + llm_enabled=False → 启动阻断，抛 RuntimeError。
- env="dev" / "staging" + llm_enabled=False → 允许启动。
- env="prod" + llm_enabled=True  → 正常通过。

仅测试 ``_enforce_prod_llm_requirement``（启动阶段的纯函数），不启动整个
FastAPI lifespan，避免触达数据库 / 调度器等重依赖。
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

from app.main import _enforce_prod_llm_requirement


class _FakeSettings:
    def __init__(
        self,
        *,
        env: str,
        llm_enabled: bool,
        llm_provider_type: str = "openai",
        llm_api_key: str | None = None,
    ) -> None:
        self.env = env
        # require_llm_in_prod 与生产代码逻辑保持一致：env 归一化到小写
        self.require_llm_in_prod = str(env or "").strip().lower() == "prod"
        self.llm_enabled = llm_enabled
        self.llm_provider_type = llm_provider_type
        self.llm_api_key = llm_api_key


def _patch_settings(settings_obj: _FakeSettings):
    # _enforce_prod_llm_requirement 内使用 `from app.core.config import settings`
    # 必须 patch 源模块 symbol 才能拦截属性访问。
    return patch("app.core.config.settings", settings_obj)


class TestLlmStartupGuard:
    def test_prod_with_llm_disabled_raises_runtime_error(self) -> None:
        s = _FakeSettings(
            env="prod", llm_enabled=False, llm_provider_type="disabled"
        )
        with _patch_settings(s), pytest.raises(RuntimeError) as exc:
            _enforce_prod_llm_requirement()
        msg = str(exc.value)
        assert "prod" in msg.lower()
        assert "LLM_PROVIDER_TYPE" in msg or "LLM_API_KEY" in msg

    def test_prod_with_llm_enabled_passes(self) -> None:
        s = _FakeSettings(
            env="prod",
            llm_enabled=True,
            llm_provider_type="openai",
            llm_api_key="sk-test",
        )
        with _patch_settings(s):
            # 不抛异常即通过
            _enforce_prod_llm_requirement()

    def test_dev_with_llm_disabled_is_allowed(self) -> None:
        s = _FakeSettings(env="dev", llm_enabled=False)
        with _patch_settings(s):
            _enforce_prod_llm_requirement()

    def test_staging_with_llm_disabled_is_allowed(self) -> None:
        s = _FakeSettings(env="staging", llm_enabled=False)
        with _patch_settings(s):
            _enforce_prod_llm_requirement()

    def test_uppercase_prod_also_blocks(self) -> None:
        """env 大小写容错：'PROD' / ' prod ' 等也视为 prod。"""
        s = _FakeSettings(env="PROD", llm_enabled=False)
        with _patch_settings(s), pytest.raises(RuntimeError):
            _enforce_prod_llm_requirement()


class TestSettingsRequireLlmInProdProperty:
    """Settings.require_llm_in_prod 对 env 值的解析。"""

    def test_require_llm_in_prod_true_when_env_is_prod(self) -> None:
        from app.core.config import Settings

        s = Settings(env="prod")
        assert s.require_llm_in_prod is True

    def test_require_llm_in_prod_false_when_env_is_dev(self) -> None:
        from app.core.config import Settings

        s = Settings(env="dev")
        assert s.require_llm_in_prod is False

    def test_require_llm_in_prod_false_when_env_default(self) -> None:
        from app.core.config import Settings

        # 默认 env = "dev"
        s = Settings()
        assert s.require_llm_in_prod is False

    def test_require_llm_in_prod_case_insensitive(self) -> None:
        from app.core.config import Settings

        assert Settings(env="PROD").require_llm_in_prod is True
        assert Settings(env=" prod ").require_llm_in_prod is True
        assert Settings(env="Prod").require_llm_in_prod is True
