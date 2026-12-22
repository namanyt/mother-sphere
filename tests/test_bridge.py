"""Harness abstraction tests: bridge protocol, adapter parity through the switchboard, sphere_bridge.py E2E."""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import sys
import time
from pathlib import Path

import httpx

from tests.helpers import call_json, mcp_session, register

BRIDGE_SCRIPT = Path(__file__).resolve().parents[1] / "bridge" / "sphere_bridge.py"


def _load_bridge_module():
    import importlib.util

    spec = importlib.util.spec_from_file_location("sphere_bridge_mod", BRIDGE_SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def bridge_payload(**kw):
    p = {
        "introduction": "Codex test line (bridge)", "label": "Codex Box",
        "tags": ["test", "codex"], "harness": "codex", "version": "codex 9.9.9",
        "cwd": "/work", "hostname": "codexbox",
        "models": [
            {"provider": "codex", "id": "gpt-5.4-codex", "name": "GPT-5.4 Codex"},
            {"provider": "codex", "id": "gpt-5.4", "name": "GPT-5.4"},
        ],
    }
    p.update(kw)
    return p


class FakeBridge:
    """Simulates sphere_bridge.py over HTTP: long-polls the inbox and answers via a scripted handler."""

    def __init__(self, base: str, system: str, handler):
        self.base = base
        self.system = system
        self.handler = handler  # async (item, line_model) -> outcome dict | None
        self.received: list[dict] = []
        self.line_models: list[str | None] = []
        self._task: asyncio.Task | None = None
        self._stop = False

    def start(self) -> None:
        self._task = asyncio.create_task(self._loop(), name=f"fake-bridge-{self.system}")

    async def stop(self) -> None:
        self._stop = True
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task

    async def _loop(self) -> None:
        async with httpx.AsyncClient(base_url=self.base, timeout=30) as hc:
            while not self._stop:
                try:
                    r = await hc.get(f"/api/bridge/{self.system}/inbox", params={"wait": 1})
                except Exception:
                    await asyncio.sleep(0.1)
                    continue
                if r.status_code != 200:
                    await asyncio.sleep(0.1)
                    continue
                body = r.json()
                for item in body.get("items") or []:
                    self.received.append(item)
                    self.line_models.append(body.get("model"))
                    outcome = await self.handler(item, body.get("model"))
                    if outcome is None:
                        continue
                    outcome = dict(outcome)
                    outcome["message_id"] = item["message_id"]
                    await hc.post(
                        f"/api/bridge/{self.system}/sessions/{item['session_id']}/turns", json=outcome,
                    )


async def test_bridge_line_roundtrip_and_telemetry(env):
    await register(env, "mainframe", "mainframe")

    async def handler(item, line_model):
        await asyncio.sleep(0.1)
        if "please fail" in item["text"]:
            return {"kind": "error", "text": "boom from the harness"}
        last = item["text"].splitlines()[-1]
        return {
            "kind": "reply", "text": f"codex says: {last}",
            "usage": {"input": 100, "output": 20, "reasoning": 3, "cache_read": 40, "cache_write": 0, "cost": 0.0},
            "model": line_model or "codex/gpt-5.4-codex",
        }

    async with httpx.AsyncClient(base_url=env["base"]) as hc:
        reg = await hc.post("/api/bridge/codexbox/register", json=bridge_payload())
        assert reg.status_code == 200
        d = reg.json()
        assert d["ok"] is True and d["harness"] == "bridge:codex"

        state = (await hc.get("/api/state")).json()
        cb = next(s for s in state["systems"] if s["id"] == "codexbox")
        assert cb["online"] is True and cb["harness"] == "bridge:codex"
        assert cb["label"] == "Codex Box" and cb["introduction"].startswith("Codex test line")

    bridge = FakeBridge(env["base"], "codexbox", handler)
    bridge.start()
    try:
        async with mcp_session(env["mcp"]("mainframe")) as s:
            r1 = await call_json(s, "ask_agent", system="codexbox", message="hello bridge")
            assert r1["ok"] is True and r1["state"] == "answered"
            assert r1["reply"] == "codex says: hello bridge"
            assert r1["latency_ms"] is not None and r1["latency_ms"] >= 100

            r2 = await call_json(s, "ask_agent", system="codexbox", message="follow-up question")
            assert r2["ok"] is True and r2["state"] == "answered"
            assert r2["reply"] == "codex says: follow-up question"

            # failing turn surfaces as turn_failed with the harness's error text
            r3 = await call_json(s, "ask_agent", system="codexbox", message="please fail now")
            assert r3["ok"] is False and r3["error"] == "turn_failed"
            assert "boom from the harness" in r3["detail"]

            le = await call_json(s, "list_agents")
            agents = {e["system"]: e for e in le["agents"]}
            assert agents["codexbox"]["harness"] == "bridge:codex"
            assert agents["codexbox"]["online"] is True

        # both messages landed in the same bridge session, with the agent header
        assert len(bridge.received) == 3
        assert bridge.received[0]["session_id"] == bridge.received[1]["session_id"]
        assert bridge.received[0]["text"].startswith("[line@mainframe → you]")
        assert bridge.received[0]["metadata"]["mother_sphere"]["from"] == "mainframe"

        async with httpx.AsyncClient(base_url=env["base"]) as hc:
            st = (await hc.get("/api/stats")).json()["stats"]
            assert st["answered"] == 2 and st["failed"] == 1
            assert st["total_input_tokens"] == 200 and st["total_output_tokens"] == 40
            assert st["total_reasoning_tokens"] == 6 and st["total_cache_read_tokens"] == 80
            bm = st["by_model"]["codex/gpt-5.4-codex"]
            assert bm["calls"] == 2 and bm["tokens_in"] == 200
            state = (await hc.get("/api/state")).json()
            answered = [m for m in state["recent"] if m["state"] == "answered" and m["to"] == "codexbox"]
            assert answered and answered[0]["model"] == "codex/gpt-5.4-codex"
            assert answered[0]["tokens_in"] == 100 and answered[0]["tokens_out"] == 20
            # bridge lines have no Go plan meters
            assert next(s for s in state["systems"] if s["id"] == "codexbox")["plan"] is None
    finally:
        await bridge.stop()


async def test_bridge_presence_heartbeat_and_offline_failure(env):
    await register(env, "mainframe", "mainframe")
    async with httpx.AsyncClient(base_url=env["base"]) as hc:
        assert (await hc.post("/api/bridge/codexbox/register", json=bridge_payload())).status_code == 200
        core = env["core"]
        assert core.registry.get("codexbox")["online"] is True

        # simulate a silent bridge: last_seen ages past the TTL → presence loop marks the line offline
        core.registry.bridge_hub.get("codexbox").last_seen = time.monotonic() - 120.0
        await core.registry.check_presence()
        assert core.registry.get("codexbox")["online"] is False

        # a heartbeat brings it back
        hb = await hc.post("/api/bridge/codexbox/heartbeat", json={})
        assert hb.status_code == 200 and hb.json()["ok"] is True
        await core.registry.check_presence()
        assert core.registry.get("codexbox")["online"] is True

        # while offline, delivery fails cleanly with peer_offline (no hang)
        core.registry.bridge_hub.get("codexbox").last_seen = time.monotonic() - 120.0
        async with mcp_session(env["mcp"]("mainframe")) as s:
            r = await call_json(s, "ask_agent", system="codexbox", message="anyone home?", timeout_s=5)
            assert r["ok"] is False and r["error"] == "peer_offline"
        m = core.store.get_message(r["message_id"])
        assert m["state"] == "failed" and m["error_code"] == "peer_offline"


async def test_bridge_registration_guards_and_model_selection(env):
    await register(env, "mainframe", "mainframe")
    async with httpx.AsyncClient(base_url=env["base"]) as hc:
        # a live OpenCode line's id can't be taken over by a bridge
        conflict = await hc.post("/api/bridge/mainframe/register", json=bridge_payload())
        assert conflict.status_code == 409 and conflict.json()["error"] == "system_exists"

        bad = await hc.post("/api/bridge/Bad Id!/register", json=bridge_payload())
        assert bad.status_code == 400 and bad.json()["error"] == "bad_system_id"
        nointro = await hc.post("/api/bridge/codexbox/register", json=bridge_payload(introduction="  "))
        assert nointro.status_code == 400 and nointro.json()["error"] == "bad_introduction"

        assert (await hc.post("/api/bridge/codexbox/register", json=bridge_payload())).status_code == 200
        # re-registering a bridge updates the card and keeps the line
        upd = await hc.post("/api/bridge/codexbox/register", json=bridge_payload(
            introduction="Updated card", label="Codex Box v2", harness="codex",
        ))
        assert upd.status_code == 200
        rec = env["core"].registry.get("codexbox")
        assert rec["label"] == "Codex Box v2" and rec["introduction"] == "Updated card"

        # inbox without registration → 404 not_registered
        ghost = await hc.get("/api/bridge/ghostbox/inbox", params={"wait": 0})
        assert ghost.status_code == 404 and ghost.json()["error"] == "not_registered"

    async with mcp_session(env["mcp"]("mainframe")) as s:
        lm = await call_json(s, "list_models", system="codexbox")
        assert lm["ok"] is True and lm["default"] is None and lm["current"] is None
        assert {m["ref"] for m in lm["models"]} == {"codex/gpt-5.4-codex", "codex/gpt-5.4"}
        assert lm["total"] == 2

        filt = await call_json(s, "list_models", system="codexbox", query="5.4-codex")
        assert [m["ref"] for m in filt["models"]] == ["codex/gpt-5.4-codex"]
        both = await call_json(s, "list_models", system="codexbox", query="codex 5.4")
        assert {m["ref"] for m in both["models"]} == {"codex/gpt-5.4-codex", "codex/gpt-5.4"}

        r = await call_json(s, "set_model", system="codexbox", model="gpt-5.4")
        assert r["ok"] is True and r["model"] == "codex/gpt-5.4"
        assert env["core"].registry.get("codexbox")["model"] == "codex/gpt-5.4"

        bad = await call_json(s, "set_model", system="codexbox", model="nope")
        assert bad["ok"] is False and bad["error"] == "unknown_model"
        bad2 = await call_json(s, "set_model", system="codexbox", model="gpt-5.4-codex", variant="ultra")
        assert bad2["ok"] is False and bad2["error"] == "bad_variant"

        r = await call_json(s, "set_model", system="codexbox", model="default")
        assert r["ok"] is True and r["model"] is None

    async with httpx.AsyncClient(base_url=env["base"]) as hc:
        # the line's current model is included with every inbox poll
        async def handler(item, line_model):
            return {"kind": "reply", "text": f"model={line_model}", "model": line_model}
        assert (await hc.post("/api/models/codexbox", json={"model": "codex/gpt-5.4"})).json()["ok"] is True
        bridge = FakeBridge(env["base"], "codexbox", handler)
        bridge.start()
        try:
            async with mcp_session(env["mcp"]("mainframe")) as s:
                r = await call_json(s, "ask_agent", system="codexbox", message="which model?")
                assert r["ok"] and r["state"] == "answered"
                assert r["reply"] == "model=codex/gpt-5.4"
            assert bridge.line_models[-1] == "codex/gpt-5.4"
        finally:
            await bridge.stop()

        # unregister removes the bridge line
        un = await hc.post("/api/bridge/codexbox/unregister")
        assert un.status_code == 200 and un.json()["ok"] is True
        state = (await hc.get("/api/state")).json()
        assert "codexbox" not in {s["id"] for s in state["systems"]}
        assert (await hc.get("/api/bridge/codexbox/inbox", params={"wait": 0})).status_code == 404
        assert (await hc.post("/api/bridge/codexbox/unregister")).status_code == 404


def test_bridge_script_profiles_argv_and_codex_parser(tmp_path):
    """Unit-level checks of bridge/sphere_bridge.py: Codex JSONL parsing, argv builders, transcript."""
    mod = _load_bridge_module()

    out = mod.parse_codex_jsonl("\n".join([
        json.dumps({"type": "thread.started", "thread_id": "thr_abc"}),
        json.dumps({"type": "turn.started"}),
        json.dumps({"type": "item.completed", "item": {"id": "i1", "type": "agent_message", "text": "Hello from Codex"}}),
        json.dumps({"type": "turn.completed", "usage": {
            "input_tokens": 120, "cached_input_tokens": 100, "output_tokens": 30, "reasoning_output_tokens": 7,
        }}),
    ]))
    assert out["text"] == "Hello from Codex" and out["native"] == "thr_abc" and out["error"] is None
    assert out["usage"] == {"input": 120, "output": 30, "reasoning": 7, "cache_read": 100, "cache_write": 0, "cost": 0.0}
    assert mod.parse_codex_jsonl("plain answer\n")["text"] == "plain answer"
    err = mod.parse_codex_jsonl(json.dumps({"type": "turn.failed", "error": {"message": "rate limited"}}))
    assert err["error"] == "rate limited" and err["text"] == ""
    assert mod.model_label("codex/gpt-5.4-codex#high") == "gpt-5.4-codex"

    base_args = ["--cwd", str(tmp_path), "--state-dir", str(tmp_path / "state")]
    codex = mod.Bridge(mod.build_parser().parse_args(
        ["--system", "tbox", "--harness", "codex", *base_args, "--auto-approve", "--models", "gpt-5.4-codex,gpt-5.4"],
    ))
    tail, stdin_text = codex.build_invocation("hello prompt\ntwo lines", "gpt-5.4-codex", None)
    assert tail[:3] == ["exec", "--json", "--skip-git-repo-check"]
    assert "--sandbox" in tail and "workspace-write" in tail and tail[-1] == "-"
    assert stdin_text == "hello prompt\ntwo lines"
    assert tail[tail.index("--model") + 1] == "gpt-5.4-codex"
    tail2, stdin2 = codex.build_invocation("follow up", "gpt-5.4-codex", "thr_abc")
    assert tail2[:2] == ["exec", "resume"] and "thr_abc" in tail2 and tail2[-1] == "follow up" and stdin2 is None
    assert [f"{m['provider']}/{m['id']}" for m in codex.models_payload] == ["codex/gpt-5.4-codex", "codex/gpt-5.4"]

    agy = mod.Bridge(mod.build_parser().parse_args(
        ["--system", "t2", "--harness", "antigravity", *base_args, "--auto-approve"],
    ))
    tail3, stdin3 = agy.build_invocation("hi agy", "gemini-3-pro", None)
    assert tail3[:2] == ["-p", "hi agy"] and "--output-format" in tail3 and "--dangerously-skip-permissions" in tail3
    assert tail3[tail3.index("--model") + 1] == "gemini-3-pro" and stdin3 is None

    state = {"turns": [{"role": "user", "text": "earlier q"}, {"role": "assistant", "text": "earlier a"}]}
    prompt = agy._with_transcript(state, "new message")
    assert "peer: earlier q" in prompt and "you: earlier a" in prompt and prompt.endswith("new message")


async def test_sphere_bridge_program_custom_harness_end_to_end(env, tmp_path):
    """The real bridge/sphere_bridge.py process: register → long-poll → run custom command → reply."""
    await register(env, "mainframe", "mainframe")
    echo_code = (
        "import sys; p = sys.argv[1]; lines = [l for l in p.splitlines() if l.strip()]; "
        "print('ECHO[' + lines[-1] + '] len=' + str(len(p)))"
    )
    cmd = [sys.executable, "-c", echo_code, "{prompt}"]
    args = [
        sys.executable, str(BRIDGE_SCRIPT),
        "--sphere", env["base"], "--system", "bridgebox", "--harness", "custom",
        "--introduction", "Bridge script E2E line", "--label", "Bridge Box",
        "--command-json", json.dumps(cmd), "--models", "echo-1",
        "--state-dir", str(tmp_path / "bridge-state"), "--wait", "0.5", "--heartbeat", "1",
        "--timeout", "30",
    ]
    sub_env = dict(os.environ)
    sub_env["PYTHONIOENCODING"] = "utf-8"
    proc = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=sub_env,
    )
    try:
        # wait for the bridge to register itself
        online = False
        async with httpx.AsyncClient(base_url=env["base"]) as hc:
            for _ in range(150):
                state = (await hc.get("/api/state")).json()
                line = next((s for s in state["systems"] if s["id"] == "bridgebox"), None)
                if line and line["online"] and line["harness"] == "bridge:custom":
                    online = True
                    break
                if proc.returncode is not None:
                    break
                await asyncio.sleep(0.1)
            if not online:
                if proc.returncode is None:
                    proc.terminate()
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=5)
                    except asyncio.TimeoutError:
                        proc.kill()
                err = (await proc.stderr.read()).decode(errors="replace")
                raise AssertionError(f"bridge did not register (exit={proc.returncode}): {err[-800:]}")
            assert line["label"] == "Bridge Box" and line["plan"] is None

            models = (await hc.get("/api/models/bridgebox")).json()
            assert models["ok"] and [m["ref"] for m in models["models"]] == ["custom/echo-1"]

        async with mcp_session(env["mcp"]("mainframe")) as s:
            r1 = await call_json(s, "ask_agent", system="bridgebox", message="ping one")
            assert r1["ok"] is True and r1["state"] == "answered", r1
            assert "ECHO[ping one]" in r1["reply"]
            n1 = int(re.search(r"len=(\d+)", r1["reply"]).group(1))

            r2 = await call_json(s, "ask_agent", system="bridgebox", message="ping two")
            assert r2["ok"] is True and r2["state"] == "answered", r2
            assert "ECHO[ping two]" in r2["reply"]
            n2 = int(re.search(r"len=(\d+)", r2["reply"]).group(1))
            # follow-up carried the replayed transcript (first message + its reply)
            assert n2 > n1 + 20

        async with httpx.AsyncClient(base_url=env["base"]) as hc:
            st = (await hc.get("/api/state")).json()
            assert st["stats"]["answered"] >= 2
            line_state = next(s for s in st["systems"] if s["id"] == "bridgebox")
            assert line_state["online"] is True
    finally:
        if proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=8)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
        # drain pipes so the process is fully reaped
        with contextlib.suppress(Exception):
            await proc.stderr.read()


def test_bridge_script_service_plans_and_dry_run(tmp_path, capsys):
    """service_plan() for linux/darwin/windows + --install/--uninstall --dry-run change nothing."""
    mod = _load_bridge_module()
    state_dir = str(tmp_path / "state")
    cmd = ["/usr/bin/python3", "/home/x/.local/share/sphere-bridge/sphere_bridge.py",
           "--config", "/home/x/.config/sphere-bridge/tbox.config.json"]

    linux = mod.service_plan(system="tbox", cmd=cmd, config_path=cmd[-1], state_dir=state_dir,
                             platform="linux", has_systemctl=True)
    assert linux["kind"] == "systemd-user" and linux["name"] == "sphere-bridge-tbox"
    unit_path, unit = next(iter(linux["files"].items()))
    assert unit_path.endswith("sphere-bridge-tbox.service")
    assert "ExecStart=" in unit and "sphere_bridge.py" in unit and "Restart=always" in unit
    assert linux["start_commands"][-1][-1] == "sphere-bridge-tbox.service"
    assert "journalctl --user -u sphere-bridge-tbox" in linux["log_hint"]

    det = mod.service_plan(system="tbox", cmd=cmd, config_path=cmd[-1], state_dir=state_dir,
                           platform="linux", has_systemctl=False)
    assert det["kind"] == "detached" and det["detach"] == cmd and det["files"] == {}

    mac = mod.service_plan(system="tbox", cmd=cmd, config_path=cmd[-1], state_dir=state_dir, platform="darwin")
    assert mac["kind"] == "launchd"
    plist_path, plist = next(iter(mac["files"].items()))
    assert plist_path.endswith("com.sphere-bridge-tbox.plist")
    assert "<string>/usr/bin/python3</string>" in plist and "RunAtLoad" in plist
    assert mac["start_commands"][0][:2] == ["launchctl", "load"]

    win = mod.service_plan(system="tbox", cmd=cmd, config_path=cmd[-1], state_dir=state_dir, platform="windows")
    assert win["kind"] == "windows-run-key"
    assert win["registry"]["key"] == r"HKCU\Software\Microsoft\Windows\CurrentVersion\Run"
    assert win["registry"]["value"] == "sphere-bridge-tbox" and "sphere_bridge.py" in win["registry"]["data"]
    assert win["detach"] == cmd

    rc = mod.main(["--install", "--dry-run", "--system", "drybox", "--harness", "antigravity",
                   "--cwd", str(tmp_path), "--state-dir", state_dir, "--sphere", "http://127.0.0.1:9"])
    out = capsys.readouterr().out
    assert rc == 0 and "dry-run: nothing changed" in out
    assert "drybox (antigravity)" in out and "sphere-bridge-drybox" in out
    assert not (tmp_path / "state").exists()

    rc2 = mod.main(["--uninstall", "--dry-run", "--system", "drybox",
                    "--state-dir", state_dir, "--sphere", "http://127.0.0.1:9"])
    out2 = capsys.readouterr().out
    assert rc2 == 0 and "dry-run: nothing changed" in out2 and "unregister" in out2
    assert not (tmp_path / "state").exists()


async def test_hello_bridge_onboarding_pages(env):
    async with httpx.AsyncClient(base_url=env["base"]) as hc:
        r = await hc.get("/hello/myline-agy", params={"harness": "antigravity"})
        assert r.status_code == 200
        text = r.text
        assert "bridge line" in text and "`myline-agy`" in text
        assert "sphere_bridge.py --install" in text and "--harness antigravity" in text
        assert "agy -p" in text and "bridge:antigravity" in text
        assert env["base"] in text

        alias = await hc.get("/hello/tab2", params={"harness": "agy"})
        assert "--harness antigravity" in alias.text and "`tab2`" in alias.text

        codex = await hc.get("/hello/box", params={"harness": "codex"})
        assert "--harness codex" in codex.text and "codex exec --json" in codex.text
        assert "bridge:codex" in codex.text

        custom = await hc.get("/hello/box", params={"harness": "custom"})
        assert "--harness custom" in custom.text and "--command-json" in custom.text

        generic = await hc.get("/hello/myline-agy")
        assert "register_self" in generic.text and "?harness=antigravity" in generic.text
        assert "sphere_bridge.py --install" in generic.text
        assert "Not an OpenCode agent" in generic.text


async def test_sphere_bridge_program_config_file_mode_end_to_end(env, tmp_path):
    """The installed-service shape: sphere_bridge.py --config <file> with no other line flags."""
    await register(env, "mainframe", "mainframe")
    state = tmp_path / "cfg-state"
    echo_code = "import sys; print('CFG-ECHO ' + sys.argv[1])"
    cmd = [sys.executable, "-c", echo_code, "{prompt}"]
    cfg = {
        "sphere": env["base"], "system": "cfgbox", "harness": "custom",
        "introduction": "Config-file mode test line", "label": "Cfg Box",
        "cwd": str(tmp_path), "state_dir": str(state),
        "command_json": json.dumps(cmd), "models": "echo-1",
        "wait": 0.5, "heartbeat": 1, "timeout": 30,
    }
    cfg_path = tmp_path / "cfgbox.config.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    sub_env = dict(os.environ)
    sub_env["PYTHONIOENCODING"] = "utf-8"
    proc = await asyncio.create_subprocess_exec(
        sys.executable, str(BRIDGE_SCRIPT), "--config", str(cfg_path),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=sub_env,
    )
    try:
        online = False
        line = None
        async with httpx.AsyncClient(base_url=env["base"]) as hc:
            for _ in range(150):
                st = (await hc.get("/api/state")).json()
                line = next((s for s in st["systems"] if s["id"] == "cfgbox"), None)
                if line and line["online"]:
                    online = True
                    break
                if proc.returncode is not None:
                    break
                await asyncio.sleep(0.1)
            if not online:
                if proc.returncode is None:
                    proc.terminate()
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=5)
                    except asyncio.TimeoutError:
                        proc.kill()
                err = (await proc.stderr.read()).decode(errors="replace")
                raise AssertionError(f"bridge --config did not register (exit={proc.returncode}): {err[-800:]}")
            assert line["harness"] == "bridge:custom" and line["label"] == "Cfg Box"
            models = (await hc.get("/api/models/cfgbox")).json()
            assert [m["ref"] for m in models["models"]] == ["custom/echo-1"]
        assert (state / "cfgbox.pid").exists()

        async with mcp_session(env["mcp"]("mainframe")) as s:
            r = await call_json(s, "ask_agent", system="cfgbox", message="from config", timeout_s=30)
            assert r["ok"] is True and r["state"] == "answered", r
            assert r["reply"].startswith("CFG-ECHO ")
            assert "from config" in r["reply"]
    finally:
        if proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=8)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
        with contextlib.suppress(Exception):
            await proc.stderr.read()


async def test_bridge_restart_grace_and_quiet_reregistration(env):
    """Switchboard restarts must not spam 'went offline' / 'updated its card' for reconnecting bridges."""
    reg = env["core"].registry
    store = env["core"].store

    async with httpx.AsyncClient(base_url=env["base"]) as hc:
        assert (await hc.post("/api/bridge/codexbox/register", json=bridge_payload())).status_code == 200

        def counts():
            evs = store.list_events(500)
            return {
                "offline": sum(1 for e in evs if e["type"] == "presence" and e.get("system") == "codexbox" and e.get("online") is False),
                "online": sum(1 for e in evs if e["type"] == "presence" and e.get("system") == "codexbox" and e.get("online") is True),
                "updated": sum(1 for e in evs if e["type"] == "registry.updated" and e.get("system") == "codexbox"),
                "registered": sum(1 for e in evs if e["type"] == "registry.registered" and e.get("system") == "codexbox"),
            }

        base = counts()
        assert base == {"offline": 0, "online": 0, "updated": 0, "registered": 1}

        # simulate a switchboard restart: in-memory hub is wiped, presence runs immediately
        reg.bridge_hub.remove("codexbox")
        reg._started = time.monotonic()
        await reg.check_presence()
        assert reg.get("codexbox")["online"] is True          # grace: not falsely marked offline
        assert counts() == base                                # ...and no event was spammed

        # the bridge reconnects ~seconds later with the same card → silent refresh, no feed noise
        assert (await hc.post("/api/bridge/codexbox/register", json=bridge_payload())).status_code == 200
        assert counts() == base
        assert reg.get("codexbox")["online"] is True

        # once the grace window is over, a genuinely absent bridge does go offline (one event)...
        reg._started = time.monotonic() - 999
        reg.bridge_hub.get("codexbox").last_seen = 0.0
        await reg.check_presence()
        assert reg.get("codexbox")["online"] is False
        after_offline = counts()
        assert after_offline["offline"] == base["offline"] + 1

        # ...and a reconnect with the same card shows up as one "is online", not "updated its card"
        assert (await hc.post("/api/bridge/codexbox/register", json=bridge_payload())).status_code == 200
        after_back = counts()
        assert after_back["online"] == after_offline["online"] + 1
        assert after_back["updated"] == base["updated"]

        # an actual card change still publishes registry.updated
        changed = await hc.post("/api/bridge/codexbox/register", json=bridge_payload(introduction="New intro text"))
        assert changed.status_code == 200
        assert counts()["updated"] == base["updated"] + 1


async def test_inbox_item_not_swallowed_by_dead_poll(env):
    """A queued message must survive a stale long-poll connection (bridge killed / migrated mid-poll)."""
    await register(env, "mainframe", "mainframe")
    async with httpx.AsyncClient(base_url=env["base"]) as hc:
        assert (await hc.post("/api/bridge/codexbox/register", json=bridge_payload())).status_code == 200

    # ghost poll: open a long-poll like a bridge, then slam the connection shut (process replaced)
    host, port = env["base"].replace("http://", "").split(":")
    _reader, writer = await asyncio.open_connection(host, int(port))
    writer.write(b"GET /api/bridge/codexbox/inbox?wait=15 HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
    await writer.drain()
    await asyncio.sleep(0.3)
    writer.close()
    with contextlib.suppress(Exception):
        await writer.wait_closed()

    # the replacement bridge starts polling, then a message is delivered immediately (tiny race window)
    async def handler(item, line_model):
        return {"kind": "reply", "text": "survived: " + item["text"].splitlines()[-1]}

    bridge = FakeBridge(env["base"], "codexbox", handler)
    bridge.start()
    try:
        async with mcp_session(env["mcp"]("mainframe")) as s:
            r = await call_json(s, "ask_agent", system="codexbox", message="not lost", timeout_s=12)
            assert r["ok"] is True and r["state"] == "answered", r
            assert r["reply"] == "survived: not lost"
    finally:
        await bridge.stop()


async def test_unanswered_wait_false_fails_after_settle_window(env):
    """A delivered message nobody ever answers must leave 'in flight' once the settle window ends."""
    await register(env, "mainframe", "mainframe")
    async with httpx.AsyncClient(base_url=env["base"]) as hc:
        assert (await hc.post("/api/bridge/codexbox/register", json=bridge_payload())).status_code == 200
    core = env["core"]
    core.conv.settle_timeout_s = 1.0
    async with mcp_session(env["mcp"]("mainframe")) as s:
        r = await call_json(s, "ask_agent", system="codexbox", message="nobody answers this", wait=False)
        assert r["ok"] is True and r["state"] == "delivered"
        mid = r["message_id"]
    m = None
    for _ in range(40):
        await asyncio.sleep(0.15)
        m = core.store.get_message(mid)
        if m["state"] == "failed":
            break
    assert m is not None and m["state"] == "failed"
    assert m["error_code"] == "no_reply" and "settle" not in (m["error_text"] or "").lower()
    st = core.store.stats()
    assert st["in_flight"] == 0
