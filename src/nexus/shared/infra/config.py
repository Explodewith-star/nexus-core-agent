"""应用配置。

所有配置通过环境变量注入（前缀 ``NEXUS_``），禁止在业务代码中硬编码。
"""

from __future__ import annotations

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """进程级配置。"""

    model_config = SettingsConfigDict(
        env_prefix="NEXUS_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_env: str = Field(default="local", description="local / test / staging / prod")
    log_level: str = Field(default="INFO")
    log_json: bool = Field(default=True, description="本地调试可关闭以获得彩色输出")

    database_url: str = Field(
        default="postgresql+asyncpg://nexus:nexus@localhost:5432/nexus",
        description="必须使用 asyncpg 驱动",
    )
    redis_url: str = Field(default="redis://localhost:6379/0")

    deepseek_api_key: str = Field(
        default="", description="DeepSeek 官方 API Key，禁止写入代码或提交"
    )
    deepseek_base_url: str = Field(default="https://api.deepseek.com")
    llm_model: str = Field(
        default="deepseek-flash", description="必须支持 Vision 时用 deepseek-flash"
    )

    outbox_poll_interval_seconds: float = Field(default=1.0, gt=0)
    outbox_batch_size: int = Field(default=100, gt=0)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """进程内单例。测试中可调用 ``get_settings.cache_clear()`` 重置。"""
    return Settings()
