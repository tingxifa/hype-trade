from __future__ import annotations

from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict


BASE_DIR = Path(__file__).resolve().parent.parent


class AppSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(BASE_DIR / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    trading_mode: str = "PAPER"  # PAPER | TESTNET | MAINNET
    hl_account_address: str = ""
    hl_api_secret_key: str = ""
    paper_initial_balance: float = 10000.0
    admin_username: str = "admin"
    admin_password: str = "hype123456"
    app_secret_key: str = ""
    cookie_secure: bool = False
    trust_proxy_headers: bool = False
    enable_docs: bool = False
    database_url: str = f"sqlite:///{BASE_DIR / 'data' / 'hype_trade.db'}"
    app_host: str = "127.0.0.1"
    app_port: int = 8000
    log_level: str = "INFO"


settings = AppSettings()
