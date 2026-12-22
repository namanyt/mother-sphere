"""Seed a locally running mother-sphere (http://127.0.0.1:5090) with a demo conversation via real MCP calls."""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tests.helpers import call_json, mcp_session  # noqa: E402

BASE = "http://127.0.0.1:5090"


async def reg(sid: str, mock_port: int, password: str, intro: str, tags: list[str], label: str, status: str) -> None:
    async with mcp_session(f"{BASE}/mcp/{sid}") as s:
        r = await call_json(
            s, "register_self", introduction=intro, opencode_url=f"http://127.0.0.1:{mock_port}",
            opencode_password=password, label=label, tags=tags,
        )
        print(sid, "registered:", r.get("ok"), r.get("error", ""))
        r = await call_json(s, "set_status", text=status)
        print(sid, "status:", r.get("ok"))


async def main() -> None:
    await reg("mainframe", 18101, "pw-demo-main",
              "ASUS TUF F15 (Windows 11): games, DAW, big files on D:, agent's home. 32 GB RAM, RTX 3050 Ti.",
              ["windows", "gpu", "games", "daw", "storage"], "MAINFRAME", "standing by on the desk")
    await reg("omnibook", 18102, "pw-demo-omni",
              "HP OmniBook (Arch Linux): daily driver, portable dev, 32 GB shared memory, Arc 140V.",
              ["linux", "arch", "daily-driver"], "OmniBook", "arch side ready")

    async with mcp_session(f"{BASE}/mcp/mainframe") as sm:
        r = await call_json(sm, "ask_agent", system="omnibook", message="Hi line@omnibook — status check on the switchboard?")
        print("ask1:", r.get("state"), "|", (r.get("reply") or r.get("error") or "")[:90])
        r = await call_json(sm, "ask_agent", system="omnibook",
                            message="Please check the RDR2 thermal logs and summarize the GPU throttling.")
        print("ask2:", r.get("state"), "|", (r.get("reply") or r.get("error") or "")[:90])
        r = await call_json(sm, "ask_agent", system="omnibook",
                            message="One async thing: ping me when the archive scan is done", wait=False)
        print("ask3 (async):", r.get("state"))

    async with mcp_session(f"{BASE}/mcp/omnibook") as so:
        r = await call_json(so, "ask_agent", system="mainframe",
                            message="Can you confirm D: on MAINFRAME still has the save files?")
        print("ask4 (reverse):", r.get("state"), "|", (r.get("reply") or r.get("error") or "")[:90])
    print("seed done")


if __name__ == "__main__":
    asyncio.run(main())
