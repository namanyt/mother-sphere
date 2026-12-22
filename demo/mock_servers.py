"""Run two mock OpenCode peers (mainframe on :18101, omnibook on :18102) for a local UI demo."""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import uvicorn  # noqa: E402

from tests.mock_opencode import MockState, create_mock_app  # noqa: E402


def main() -> None:
    mainframe = MockState("pw-demo-main")
    omnibook = MockState("pw-demo-omni")
    omnibook.work_delay = 0.7

    def omni_reply(sess: dict) -> str:
        syn = [m for m in sess["messages"] if m.get("type") == "synthetic"]
        text = (syn[-1]["text"].lower() if syn else "")
        if "rdr2" in text or "thermal" in text:
            return "Checked the RDR2 logs — GPU pinned at 88–89 °C, throttled to ~1.1 GHz. Repaste is the fix."
        if "status" in text or "hello" in text:
            return "OmniBook here — online on the Arch side, Arc 140V ready. Feed is clear."
        if "save" in text or "d:" in text:
            return "D: is mounted, Saves folder is right where you left it."
        return "Got it — noted. " + (syn[-1]["text"].splitlines()[-1][:80] if syn else "")

    omnibook.reply_behavior = omni_reply

    def main_reply(sess: dict) -> str:
        syn = [m for m in sess["messages"] if m.get("type") == "synthetic"]
        text = (syn[-1]["text"].lower() if syn else "")
        if "save" in text or "d:" in text:
            return "Confirmed — D:\\ on MAINFRAME has the saves (D:\\Saves)."
        return "MAINFRAME ack: " + (syn[-1]["text"].splitlines()[-1][:80] if syn else "")

    mainframe.reply_behavior = main_reply

    cfg_main = uvicorn.Config(create_mock_app(mainframe), host="127.0.0.1", port=18101, log_level="warning")
    cfg_omni = uvicorn.Config(create_mock_app(omnibook), host="127.0.0.1", port=18102, log_level="warning")

    async def run() -> None:
        await asyncio.gather(uvicorn.Server(cfg_main).serve(), uvicorn.Server(cfg_omni).serve())

    asyncio.run(run())


if __name__ == "__main__":
    main()
