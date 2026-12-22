"""Configuration for mother-sphere (env vars + optional first-boot seed file)."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path


@dataclass
class Settings:
    """Runtime configuration for the switchboard.

    Only host, port, db_path, seed_path, presence_interval, skill_path, timezone,
    max_file_bytes and public_url are bound to MOTHER_SPHERE_* environment variables (see
    load_settings); the remaining fields are constructor defaults for the conversation engine
    and the peer HTTP client.
    """
    host: str = "0.0.0.0"
    port: int = 5090
    db_path: str = "data/mother-sphere.db"
    seed_path: str | None = "config/lines.json"
    presence_interval: float = 15.0
    default_timeout_s: int = 600
    max_timeout_s: int = 3600
    http_timeout: float = 10.0
    skill_path: str = "skills/sphere/SKILL.md"
    timezone: str | None = None
    max_file_bytes: int = 20 * 1024 * 1024
    public_url: str = ""
    max_depth: int = 3
    burst_window_s: float = 120.0
    burst_limit: int = 20
    settle_timeout_s: int = 1800
    notify_async: bool = True


def load_settings() -> Settings:
    """Build a Settings instance from the MOTHER_SPHERE_* environment variables."""
    s = Settings()
    env = os.environ
    if env.get("MOTHER_SPHERE_HOST"):
        s.host = env["MOTHER_SPHERE_HOST"]
    if env.get("MOTHER_SPHERE_PORT"):
        s.port = int(env["MOTHER_SPHERE_PORT"])
    if env.get("MOTHER_SPHERE_DB"):
        s.db_path = env["MOTHER_SPHERE_DB"]
    if "MOTHER_SPHERE_SEED" in env:
        s.seed_path = env["MOTHER_SPHERE_SEED"] or None
    if env.get("MOTHER_SPHERE_PRESENCE_INTERVAL"):
        s.presence_interval = float(env["MOTHER_SPHERE_PRESENCE_INTERVAL"])
    if env.get("MOTHER_SPHERE_SKILL_PATH"):
        s.skill_path = env["MOTHER_SPHERE_SKILL_PATH"]
    if env.get("MOTHER_SPHERE_TIMEZONE"):
        s.timezone = env["MOTHER_SPHERE_TIMEZONE"].strip() or None
    if env.get("MOTHER_SPHERE_MAX_FILE_BYTES"):
        s.max_file_bytes = int(env["MOTHER_SPHERE_MAX_FILE_BYTES"])
    if env.get("MOTHER_SPHERE_PUBLIC_URL"):
        s.public_url = env["MOTHER_SPHERE_PUBLIC_URL"].strip().rstrip("/")
    return s


def load_seed(path: str | None) -> list[dict]:
    """Optional first-boot seed: config/lines.json -> list of system dicts.

    Format: {"systems": [{"id", "label", "introduction", "tags",
            "opencode_url", "password_env" | "password"}]}
    """
    if not path:
        return []
    p = Path(path)
    if not p.exists():
        return []
    data = json.loads(p.read_text(encoding="utf-8"))
    out: list[dict] = []
    for e in data.get("systems", []):
        password = e.get("password") or (
            os.environ.get(e["password_env"], "") if e.get("password_env") else ""
        )
        out.append(
            {
                "id": str(e["id"]).lower(),
                "label": e.get("label"),
                "introduction": e.get("introduction") or e.get("description") or "",
                "tags": e.get("tags") or [],
                "opencode_url": e["opencode_url"],
                "opencode_password": password,
            }
        )
    return out
