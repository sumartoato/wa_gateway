"""Konfigurasi dari environment (.env)."""
import os
from dataclasses import dataclass, field


@dataclass(frozen=True)
class Settings:
    session: str = field(default_factory=lambda: os.getenv("SESSION_NAME", "default"))
    db_path: str = field(default_factory=lambda: os.getenv("WA_DB", "data/session.db"))
    api_key: str = field(default_factory=lambda: os.getenv("GATEWAY_API_KEY", ""))
    webhook_url: str = field(default_factory=lambda: os.getenv("WEBHOOK_URL", ""))
    webhook_hmac_key: str = field(default_factory=lambda: os.getenv("WEBHOOK_HMAC_KEY", ""))
    webhook_events: tuple[str, ...] = field(default_factory=lambda: tuple(
        e.strip() for e in os.getenv("WEBHOOK_EVENTS", "message").split(",") if e.strip()))
    dashboard_user: str = field(default_factory=lambda: os.getenv("DASHBOARD_USERNAME", "admin"))
    dashboard_password: str = field(default_factory=lambda: os.getenv("DASHBOARD_PASSWORD", ""))
    history_dir: str = field(default_factory=lambda: os.getenv("HISTORY_DIR", "log/log_history"))
    wa_enabled: bool = field(default_factory=lambda: os.getenv("WA_ENABLED", "true").lower() != "false")
