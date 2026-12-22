"""Configuration for eve-call (env vars + optional first-boot seed file)."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path


@dataclass
class Settings:
    host: str = "0.0.0.0"
    port: int = 5090
    db_path: str = "data/eve-call.db"
    seed_path: str | None = "config/eves.json"
    presence_interval: float = 15.0
    default_timeout_s: int = 600
    max_timeout_s: int = 3600
    http_timeout: float = 10.0
    skill_path: str = "skills/eve-call/SKILL.md"
    max_depth: int = 3
    burst_window_s: float = 120.0
    burst_limit: int = 20
    settle_timeout_s: int = 1800
    notify_async: bool = True


def load_settings() -> Settings:
    s = Settings()
    env = os.environ
    if env.get("EVE_CALL_HOST"):
        s.host = env["EVE_CALL_HOST"]
    if env.get("EVE_CALL_PORT"):
        s.port = int(env["EVE_CALL_PORT"])
    if env.get("EVE_CALL_DB"):
        s.db_path = env["EVE_CALL_DB"]
    if "EVE_CALL_SEED" in env:
        s.seed_path = env["EVE_CALL_SEED"] or None
    if env.get("EVE_CALL_PRESENCE_INTERVAL"):
        s.presence_interval = float(env["EVE_CALL_PRESENCE_INTERVAL"])
    if env.get("EVE_CALL_SKILL_PATH"):
        s.skill_path = env["EVE_CALL_SKILL_PATH"]
    return s


def load_seed(path: str | None) -> list[dict]:
    """Optional first-boot seed: config/eves.json -> list of system dicts.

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
