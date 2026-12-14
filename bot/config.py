"""Settings, all read from the environment (/opt/ipabot/.env on the server)."""

from __future__ import annotations

import os
from dataclasses import dataclass

MB = 1024 * 1024


def _int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    return int(raw) if raw else default


def _ids(raw: str) -> frozenset[int]:
    ids = set()
    for part in raw.replace(";", ",").replace(" ", ",").split(","):
        part = part.strip()
        if part:
            ids.add(int(part))
    return frozenset(ids)


@dataclass(frozen=True)
class Config:
    token: str
    allowed_user_ids: frozenset[int]
    bot_api_url: str
    bot_api_dir: str
    jobs_dir: str
    max_upload: int
    max_unpacked: int
    job_timeout: int
    max_queue: int
    max_files: int
    min_free_disk: int
    job_ttl: int
    max_zip_entries: int = 200_000
    # Roles, settings, users, audit and stats (bot/access.py). Mounted into the bot only, never
    # into the worker. Created (0700) on the first write when missing.
    state_dir: str = "/state"

    @property
    def owners(self) -> frozenset[int]:
        """ALLOWED_USER_IDS: the owners. Never stored, never demoted, banned or limited."""
        return self.allowed_user_ids

    @classmethod
    def from_env(cls) -> "Config":
        token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
        if not token:
            raise SystemExit("TELEGRAM_BOT_TOKEN is not set")
        allowed = _ids(os.environ.get("ALLOWED_USER_IDS", ""))
        if not allowed:
            raise SystemExit("ALLOWED_USER_IDS is empty: refusing to start an open bot")
        return cls(
            token=token,
            allowed_user_ids=allowed,
            bot_api_url=os.environ.get("BOT_API_URL", "http://telegram-bot-api:8081"),
            bot_api_dir=os.path.realpath(os.environ.get("BOT_API_DIR", "/var/lib/telegram-bot-api")),
            jobs_dir=os.environ.get("JOBS_DIR", "/jobs"),
            max_upload=_int("MAX_UPLOAD_MB", 1536) * MB,
            max_unpacked=_int("MAX_UNPACKED_MB", 4096) * MB,
            job_timeout=_int("JOB_TIMEOUT_SEC", 600),
            max_queue=_int("MAX_QUEUE", 3),
            max_files=_int("MAX_FILES_PER_JOB", 20),
            min_free_disk=_int("MIN_FREE_DISK_GB", 10) * 1024 * MB,
            job_ttl=_int("JOB_TTL_MIN", 60) * 60,
            max_zip_entries=_int("MAX_ZIP_ENTRIES", 200_000),
            state_dir=os.environ.get("STATE_DIR", "").strip() or "/state",
        )
