from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    bot_token: str
    owner_id: int
    supabase_url: str
    supabase_service_key: str
    tts_api_url: str
    github_token: str = ""
    github_repo: str = ""
    github_workflow_file: str = "worker.yml"
    github_ref: str = "main"
    webhook_secret: str = ""
    brand_name: str = "Team Dora"
    log_channel_id: int | None = None
    log_channel_enabled: bool = True


def _req_env(name: str) -> str:
    val = os.environ.get(name, "").strip()
    if not val:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return val


def _parse_optional_int(name: str) -> int | None:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError as exc:
        raise RuntimeError(f"Invalid integer environment variable: {name}") from exc


def _parse_bool(name: str, default: bool = True) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


def load_settings() -> Settings:
    bot_token = _req_env("BOT_TOKEN")
    owner_id = int(_req_env("OWNER_ID"))
    supabase_url = _req_env("SUPABASE_URL").rstrip("/")
    supabase_service_key = _req_env("SUPABASE_SERVICE_KEY")
    tts_api_url = _req_env("TTS_API_URL")

    log_channel_id = _parse_optional_int("LOG_CHANNEL_ID")
    log_channel_enabled = _parse_bool("LOG_CHANNEL_ENABLED", default=True) and log_channel_id is not None

    return Settings(
        bot_token=bot_token,
        owner_id=owner_id,
        supabase_url=supabase_url,
        supabase_service_key=supabase_service_key,
        tts_api_url=tts_api_url,
        github_token=os.environ.get("GITHUB_TOKEN", "").strip(),
        github_repo=os.environ.get("GITHUB_REPO", "").strip(),
        github_workflow_file=os.environ.get("GITHUB_WORKFLOW_FILE", "worker.yml").strip() or "worker.yml",
        github_ref=os.environ.get("GITHUB_REF", "main").strip() or "main",
        webhook_secret=os.environ.get("WEBHOOK_SECRET", "").strip(),
        brand_name=os.environ.get("BRAND_NAME", "Team Dora").strip() or "Team Dora",
        log_channel_id=log_channel_id,
        log_channel_enabled=log_channel_enabled,
    )
