#!/usr/bin/env python3
"""eve_bridge.py - the ultra-light Mother Sphere bridge for non-OpenCode harnesses.

Runs on the machine that hosts the Eve (Codex CLI, Antigravity CLI, or any command that takes a
prompt and prints a reply). It dials OUT to the Mother Sphere switchboard - no inbound ports:

  1. registers itself as the line for <system-id>   POST /api/bridge/<system>/register
  2. long-polls for incoming messages               GET  /api/bridge/<system>/inbox
  3. runs the harness CLI with the message
  4. posts the reply (+ tokens/cost when reported)  POST /api/bridge/<system>/sessions/<sid>/turns

A heartbeat thread keeps the line online while the harness is busy. Conversation continuity across
messages in the same thread is kept per session: natively (Codex thread ids) and/or by replaying a
bounded transcript with the next prompt.

Stdlib only, Python 3.8+, single file. Try `--help`; full setup notes in bridge/README.md.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

BRIDGE_VERSION = "1.0.0"
DEFAULT_SPHERE = "http://100.125.64.7:5090"
USER_AGENT = "eve-bridge/" + BRIDGE_VERSION

PROFILES = {
    "codex": {"bin": "codex", "version_cmd": ["--version"], "parser": "codex-jsonl", "native_resume": True},
    "antigravity": {"bin": "agy", "version_cmd": ["--version"], "parser": "text", "native_resume": False},
    "custom": {"bin": None, "version_cmd": None, "parser": "text", "native_resume": False},
}

EPILOG = """\
harness presets
  codex        runs: codex exec --json --skip-git-repo-check [--model M] -   (prompt on stdin)
               resumes the same Codex thread on follow-ups (codex exec resume <thread_id>)
               --auto-approve adds: --sandbox workspace-write
  antigravity  runs: agy -p "<prompt>" --output-format text [--model M]
               --auto-approve adds: --dangerously-skip-permissions
  custom       runs your own argv template: --command-json '["prog","--flag","{prompt}"]'
               placeholders: {prompt} {model}; if {prompt} is absent the prompt goes to stdin

examples
  python3 eve_bridge.py --system omnibook --harness codex --cwd ~/work \\
      --introduction "OmniBook - Arch laptop (Codex)" --models "gpt-5.4-codex,gpt-5.4"
  python3 eve_bridge.py --system tablet --harness antigravity --cwd ~/work \\
      --introduction "Tablet - Antigravity CLI"
  python3 eve_bridge.py --system demo --harness custom \\
      --command-json '["python3","examples/echo_agent.py","--prompt","{prompt}"]'
"""


class HarnessError(Exception):
    pass


def _int(v) -> int:
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


def _short(s: str, n: int) -> str:
    s = " ".join(str(s or "").split())
    return s if len(s) <= n else s[: n - 1] + "..."


def _ascii(s: str) -> str:
    try:
        s.encode("ascii")
        return s
    except UnicodeEncodeError:
        return s.encode("ascii", "replace").decode("ascii")


def model_label(ref) -> str | None:
    """'provider/id#variant' -> the label the harness CLI expects ('id')."""
    if not ref:
        return None
    base = str(ref).split("#", 1)[0]
    return base.split("/", 1)[1] if "/" in base else base


def http_json(method: str, url: str, payload=None, timeout: float = 30.0):
    """Minimal JSON-over-HTTP helper. Returns (status_code, parsed_body_dict)."""
    data = None
    headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            try:
                body = json.loads(raw) if raw else {}
            except ValueError:
                body = {"raw": raw[:300]}
            return int(resp.status), body if isinstance(body, dict) else {"data": body}
    except urllib.error.HTTPError as e:
        raw = ""
        try:
            raw = e.read().decode("utf-8", "replace")
        except Exception:
            pass
        try:
            body = json.loads(raw) if raw else {}
        except ValueError:
            body = {"raw": raw[:300]}
        return int(e.code), body if isinstance(body, dict) else {"data": body}


# ----------------------------------------------------------------------------------------------
# Output parsers: harness stdout -> {"text", "usage", "native", "error"}
# ----------------------------------------------------------------------------------------------
def parse_codex_jsonl(stdout: str) -> dict:
    texts: list[str] = []
    usage = None
    native = None
    error = None
    saw_event = False
    for line in stdout.splitlines():
        s = line.strip()
        if not s.startswith("{"):
            continue
        try:
            ev = json.loads(s)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        saw_event = True
        t = ev.get("type")
        if t == "thread.started":
            native = ev.get("thread_id") or native
        elif t == "item.completed":
            item = ev.get("item") or {}
            if isinstance(item, dict) and item.get("type") == "agent_message" and item.get("text"):
                texts.append(str(item["text"]))
        elif t == "turn.completed":
            u = ev.get("usage") or {}
            if isinstance(u, dict):
                usage = {
                    "input": _int(u.get("input_tokens")),
                    "output": _int(u.get("output_tokens")),
                    "reasoning": _int(u.get("reasoning_output_tokens")),
                    "cache_read": _int(u.get("cached_input_tokens")),
                    "cache_write": 0,
                    "cost": 0.0,
                }
        elif t in ("turn.failed", "error"):
            err = ev.get("error") if t == "turn.failed" else ev.get("message")
            if isinstance(err, dict):
                err = err.get("message") or err.get("detail") or json.dumps(err, ensure_ascii=False)
            error = str(err or "turn failed")
    if not saw_event:
        # not JSONL at all - treat stdout as a plain reply
        return {"text": stdout.strip(), "usage": None, "native": None, "error": None}
    text = "\n\n".join(x.strip() for x in texts if x and x.strip())
    return {"text": text, "usage": usage, "native": native, "error": error}


def parse_output(profile: str, stdout: str) -> dict:
    if profile == "codex":
        return parse_codex_jsonl(stdout)
    return {"text": (stdout or "").strip(), "usage": None, "native": None, "error": None}


# ----------------------------------------------------------------------------------------------
# The bridge
# ----------------------------------------------------------------------------------------------
class Bridge:
    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.sphere = args.sphere.rstrip("/")
        self.system = args.system.strip().lower()
        self.harness = args.harness
        self.cwd = os.path.abspath(os.path.expanduser(args.cwd))
        self.provider = (args.provider or self.harness).strip().lower() or self.harness
        self.introduction = (args.introduction or "").strip() or (
            f"Eve on {self.system} - a {self.harness} CLI bridge line on this machine."
        )
        self.tags = [t.strip() for t in (args.tags or "").split(",") if t.strip()][:16]
        self.models_payload = self._models_payload(args.models or "")
        self.extra_argv = self._json_list(args.extra_args, "--extra-args")
        self.command_argv = self._json_list(args.command_json, "--command-json")
        if self.harness == "custom" and not self.command_argv:
            raise SystemExit("custom harness requires --command-json '[\"prog\", \"{prompt}\"]'")
        if not os.path.isdir(self.cwd):
            raise SystemExit(f"--cwd is not a directory: {self.cwd}")

        state_dir = Path(os.path.expanduser(args.state_dir))
        try:
            state_dir.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            raise SystemExit(f"cannot create state dir {state_dir}: {e}")
        self.state_path = state_dir / f"{self.system}.json"
        self.state = {"sessions": {}}
        self._load_state()

        self.registered = False
        self.fatal = False
        self._stop = threading.Event()
        self._exe_cache: dict[str, tuple[list[str], bool]] = {}
        self.harness_version = self._detect_version()

    # -- small helpers ---------------------------------------------------------
    @staticmethod
    def _json_list(raw, flag: str) -> list[str]:
        if not raw:
            return []
        try:
            val = json.loads(raw)
        except ValueError as e:
            raise SystemExit(f"{flag} must be a JSON list of strings: {e}")
        if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
            raise SystemExit(f"{flag} must be a JSON list of strings")
        return val

    def _models_payload(self, raw: str) -> list[dict]:
        out = []
        for label in raw.split(","):
            label = label.strip()
            if label:
                out.append({"provider": self.provider, "id": label, "name": label, "variants": []})
        return out

    def log(self, msg: str) -> None:
        line = time.strftime("[%H:%M:%S] ") + f"[eve-bridge:{self.system}] " + _ascii(msg)
        print(line, file=sys.stderr, flush=True)

    def vlog(self, msg: str) -> None:
        if self.args.verbose:
            self.log(msg)

    def api(self, path: str) -> str:
        return self.sphere + path

    # -- state -------------------------------------------------------------------
    def _load_state(self) -> None:
        try:
            with open(self.state_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and isinstance(data.get("sessions"), dict):
                self.state = data
        except FileNotFoundError:
            pass
        except Exception as e:
            self.log(f"could not read state file ({e}); starting fresh")

    def _save_state(self) -> None:
        try:
            tmp = self.state_path.with_suffix(".tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.state, f, ensure_ascii=False)
            os.replace(tmp, self.state_path)
        except OSError as e:
            self.log(f"could not save state ({e})")

    # -- executable resolution ---------------------------------------------------
    def _exe_for_profile(self) -> str:
        if self.harness == "custom":
            return self.command_argv[0]
        return self.args.bin or PROFILES[self.harness]["bin"]

    def _resolve_exe(self, exe: str) -> tuple[list[str], bool]:
        """PATH-resolve the binary (PATHEXT-aware). On Windows wrap .cmd/.bat shims in cmd.exe."""
        cached = self._exe_cache.get(exe)
        if cached is not None:
            return cached
        if os.path.isabs(exe) or os.sep in exe or (os.altsep and os.altsep in exe):
            path = exe
            if not os.path.exists(path):
                raise HarnessError(f"'{exe}' does not exist - check --bin")
        else:
            found = shutil.which(exe)
            if not found:
                raise HarnessError(
                    f"'{exe}' was not found on PATH - install the {self.harness} CLI or pass --bin"
                )
            path = found
        is_cmd = False
        if os.name == "nt" and path.lower().endswith((".cmd", ".bat")):
            is_cmd = True
            prefix = [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/s", "/c", path]
        else:
            prefix = [path]
        self._exe_cache[exe] = (prefix, is_cmd)
        return prefix, is_cmd

    def _detect_version(self) -> str:
        prof = PROFILES[self.harness]
        if not prof["version_cmd"]:
            return ""
        try:
            prefix, _ = self._resolve_exe(self._exe_for_profile())
            proc = subprocess.run(
                prefix + list(prof["version_cmd"]), capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=10,
            )
            lines = (proc.stdout or "").strip().splitlines()
            return (lines[0].strip() if lines else "")[:80]
        except Exception:
            return ""

    # -- registration / presence ---------------------------------------------------
    def _register_payload(self) -> dict:
        return {
            "introduction": self.introduction,
            "label": self.args.label or self.system,
            "tags": self.tags,
            "harness": self.harness,
            "version": self.harness_version,
            "cwd": self.cwd,
            "hostname": socket.gethostname(),
            "models": self.models_payload,
        }

    def register(self) -> bool:
        try:
            status, body = http_json(
                "POST", self.api(f"/api/bridge/{self.system}/register"),
                self._register_payload(), timeout=20.0,
            )
        except Exception as e:
            self.log(f"switchboard unreachable ({_short(e, 120)}) - retrying in 5s")
            return False
        if status == 200 and body.get("ok"):
            if not self.registered:
                self.log(f"registered on {self.sphere} as '{self.system}' ({self.harness})")
                self.vlog(f"cwd={self.cwd} models={len(self.models_payload)} exe={self._exe_for_profile()}")
            self.registered = True
            return True
        err = body.get("error") or f"HTTP {status}"
        if err in ("bad_system_id", "bad_introduction", "system_exists"):
            self.log(f"registration rejected: {err}: {body.get('detail') or ''}")
            self.fatal = True
            return False
        self.log(f"registration failed ({err}): {body.get('detail') or _short(body, 160)}")
        return False

    def _heartbeat_loop(self) -> None:
        interval = max(2.0, float(self.args.heartbeat))
        while not self._stop.wait(interval):
            if not self.registered:
                continue
            try:
                status, _ = http_json(
                    "POST", self.api(f"/api/bridge/{self.system}/heartbeat"), {}, timeout=10.0,
                )
                if status == 404:
                    self.registered = False
            except Exception:
                pass

    # -- harness invocation ----------------------------------------------------------
    def build_invocation(self, prompt: str, model: str | None, native: str | None):
        """-> (argv_tail_without_exe, stdin_text_or_None)"""
        extra = list(self.extra_argv)
        auto = bool(self.args.auto_approve)
        if self.harness == "codex":
            if native:
                tail = ["exec", "resume", "--json", "--skip-git-repo-check"]
                if auto:
                    tail += ["--sandbox", "workspace-write"]
                tail += extra
                if model:
                    tail += ["--model", model]
                tail += [native, prompt]
                return tail, None
            tail = ["exec", "--json", "--skip-git-repo-check"]
            if auto:
                tail += ["--sandbox", "workspace-write"]
            tail += extra
            if model:
                tail += ["--model", model]
            tail += ["-"]
            return tail, prompt  # prompt on stdin (no command-line length limits)
        if self.harness == "antigravity":
            tail = ["-p", prompt, "--output-format", "text"]
            if auto:
                tail += ["--dangerously-skip-permissions"]
            tail += extra
            if model:
                tail += ["--model", model]
            return tail, None
        # custom argv template
        has_prompt_ph = any("{prompt}" in p for p in self.command_argv)
        tail = []
        for part in self.command_argv[1:]:
            tail.append(part.replace("{prompt}", prompt).replace("{model}", model or ""))
        return tail, (None if has_prompt_ph else prompt)

    def _invoke(self, prompt: str, model: str | None, native: str | None) -> dict:
        tail, stdin_text = self.build_invocation(prompt, model, native)
        prefix, _is_cmd = self._resolve_exe(self._exe_for_profile())
        argv = prefix + tail
        if native and os.name == "nt" and len(subprocess.list2cmdline(argv)) > 30000:
            raise HarnessError("prompt too long for a Windows command line with resume")
        env = dict(os.environ)
        env["EVE_BRIDGE"] = "1"
        env["EVE_SYSTEM"] = self.system
        env["EVE_SPHERE_URL"] = self.sphere
        self.vlog("run: " + _short(" ".join(argv[:8]) + (" ..." if len(argv) > 8 else ""), 160))
        try:
            proc = subprocess.run(
                argv, input=stdin_text, cwd=self.cwd, env=env, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=float(self.args.timeout),
            )
        except FileNotFoundError:
            raise HarnessError(f"'{self._exe_for_profile()}' was not found - install the {self.harness} CLI or pass --bin")
        except subprocess.TimeoutExpired:
            raise HarnessError(f"harness timed out after {float(self.args.timeout):.0f}s")
        except OSError as e:
            raise HarnessError(f"could not start the harness: {e}")
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()
            raise HarnessError(f"exit code {proc.returncode}: {(detail[-700:] if detail else 'no output')}")
        res = parse_output(self.harness, proc.stdout)
        if res.get("error") and not res.get("text"):
            raise HarnessError(str(res["error"]))
        return res

    def _native_allowed(self) -> bool:
        prof = PROFILES[self.harness]
        if not prof["native_resume"]:
            return False
        if os.name == "nt":
            try:
                _prefix, is_cmd = self._resolve_exe(self._exe_for_profile())
            except HarnessError:
                return False
            if is_cmd:
                return False  # resume prompts (multi-line) can't pass safely through a .cmd shim
        return True

    def _with_transcript(self, state: dict, text: str) -> str:
        turns = state.get("turns") or []
        if not turns:
            return text
        budget = max(500, int(self.args.history_chars))
        picked: list[str] = []
        used = 0
        for t in reversed(turns):
            label = "you" if t.get("role") == "assistant" else "peer"
            chunk = f"{label}: {t.get('text') or ''}"
            if used + len(chunk) > budget:
                if not picked:
                    picked.append(chunk[:budget])
                break
            picked.append(chunk)
            used += len(chunk) + 2
        picked.reverse()
        return (
            "Earlier turns in this eve-call thread (peer = the other Eve, you = replies from this machine):\n\n"
            + "\n\n".join(picked)
            + "\n\n---\n\n"
            + text
        )

    def _remember(self, state: dict, text: str, reply: str) -> None:
        turns = state.setdefault("turns", [])
        turns.append({"role": "user", "text": text})
        turns.append({"role": "assistant", "text": reply})
        cap = max(2000, int(self.args.history_chars) * 2)
        while len(turns) > 2 and (len(turns) > 40 or sum(len(t.get("text") or "") for t in turns) > cap):
            del turns[:2]

    def run_harness(self, session_id: str, text: str, line_model: str | None) -> dict:
        model = model_label(line_model)
        sessions = self.state.setdefault("sessions", {})
        state = sessions.setdefault(session_id, {"native": None, "turns": []})

        if state.get("native") and self._native_allowed():
            try:
                res = self._invoke(text, model, state["native"])
                return self._finish(state, text, res, line_model)
            except HarnessError as e:
                self.log(f"native resume failed ({_short(str(e), 160)}) - retrying fresh with transcript")
                state["native"] = None
                self._save_state()

        prompt = self._with_transcript(state, text)
        res = self._invoke(prompt, model, None)
        return self._finish(state, text, res, line_model)

    def _finish(self, state: dict, text: str, res: dict, line_model: str | None) -> dict:
        reply = res.get("text") or ""
        outcome: dict = {"kind": "reply", "text": reply}
        if res.get("usage"):
            outcome["usage"] = res["usage"]
        if res.get("model") or line_model:
            outcome["model"] = res.get("model") or line_model
        if res.get("native"):
            state["native"] = res["native"]
        self._remember(state, text, reply)
        self._save_state()
        return outcome

    # -- work handling ------------------------------------------------------------------
    def handle_item(self, item: dict, line_model: str | None) -> None:
        session_id = str(item.get("session_id") or "default")
        message_id = str(item.get("message_id") or "")
        text = str(item.get("text") or "")
        meta = item.get("metadata") or {}
        sender = ""
        if isinstance(meta, dict):
            sender = str((meta.get("eve_call") or {}).get("from") or "")
        self.log(f"<- {sender or '?'}: {_short(text, 90)}")
        t0 = time.time()
        try:
            outcome = self.run_harness(session_id, text, line_model)
        except HarnessError as e:
            outcome = {"kind": "error", "text": str(e)}
        except Exception as e:  # never leave the switchboard waiting on a crash
            outcome = {"kind": "error", "text": f"bridge error: {e.__class__.__name__}: {e}"}
        dt = time.time() - t0
        outcome["message_id"] = message_id
        if outcome.get("kind") == "reply":
            self.log(f"-> reply in {dt:.1f}s ({len(outcome.get('text') or '')} chars)")
        else:
            self.log(f"-> failed in {dt:.1f}s: {_short(outcome.get('text') or '', 200)}")
        self.post_outcome(session_id, outcome)

    def post_outcome(self, session_id: str, outcome: dict) -> bool:
        sid_q = urllib.parse.quote(session_id, safe="")
        url = self.api(f"/api/bridge/{self.system}/sessions/{sid_q}/turns")
        for attempt in range(4):
            try:
                status, body = http_json("POST", url, outcome, timeout=15.0)
            except Exception as e:
                status, body = 0, {"error": str(e)}
            if status == 200:
                return True
            if status == 404:
                self.register()
                continue
            if status == 0 or status >= 500:
                time.sleep(1 + attempt)
                continue
            self.log(f"switchboard rejected the turn ({status}): {_short(body, 200)}")
            return False
        self.log("could not deliver the turn outcome - giving up on this message")
        return False

    # -- main loop ------------------------------------------------------------------------
    def run(self) -> int:
        self.log(
            f"eve-bridge {BRIDGE_VERSION} -> {self.sphere} | system={self.system} harness={self.harness} "
            f"cwd={self.cwd}" + (f" | {self.harness_version}" if self.harness_version else "")
        )
        self.log(f"dashboard: {self.sphere}/  (line '{self.system}')")
        hb = threading.Thread(target=self._heartbeat_loop, name="heartbeat", daemon=True)
        hb.start()
        try:
            while not self._stop.is_set():
                if not self.registered:
                    if not self.register():
                        if self.fatal:
                            return 2
                        time.sleep(5)
                        continue
                try:
                    status, body = http_json(
                        "GET", self.api(f"/api/bridge/{self.system}/inbox") + f"?wait={float(self.args.wait):g}",
                        timeout=float(self.args.wait) + 15.0,
                    )
                except Exception as e:
                    self.registered = False
                    self.log(f"switchboard unreachable ({_short(e, 100)}) - retrying in 3s")
                    time.sleep(3)
                    continue
                if status == 404:
                    self.log("line is not registered on the switchboard - re-registering")
                    self.registered = False
                    continue
                if status != 200 or not body.get("ok"):
                    self.log(f"inbox error ({status}): {_short(body, 160)}")
                    time.sleep(2)
                    continue
                line_model = body.get("model")
                for item in body.get("items") or []:
                    if isinstance(item, dict):
                        self.handle_item(item, line_model)
        except KeyboardInterrupt:
            self.log("stopping (interrupted)")
        finally:
            self._stop.set()
        return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="eve_bridge.py",
        description="Connect a CLI harness (Codex, Antigravity, or any prompt->reply command) to "
                    "Mother Sphere as an Eve line.",
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--sphere", default=os.environ.get("EVE_SPHERE_URL", DEFAULT_SPHERE),
                   help=f"Mother Sphere base URL (default {DEFAULT_SPHERE}, env EVE_SPHERE_URL)")
    p.add_argument("--system", required=True, help="line id on the switchboard (one Eve per system)")
    p.add_argument("--harness", required=True, choices=sorted(PROFILES), help="which CLI harness to wrap")
    p.add_argument("--introduction", "--intro", dest="introduction", default=None,
                   help="your introduction card shown to the other Eves")
    p.add_argument("--label", default=None, help="display name (default: the system id)")
    p.add_argument("--tags", default="", help="comma-separated tags, e.g. linux,codex,dev")
    p.add_argument("--provider", default=None,
                   help="model provider namespace for refs (default: the harness name)")
    p.add_argument("--models", default="",
                   help="comma-separated model labels to expose in the switchboard picker")
    p.add_argument("--cwd", default=os.getcwd(), help="working directory the harness runs in")
    p.add_argument("--bin", default=None, help="path to the harness binary (default: codex / agy from PATH)")
    p.add_argument("--command-json", default=None,
                   help="custom harness argv template (JSON list, placeholders {prompt} {model})")
    p.add_argument("--auto-approve", action="store_true",
                   help="let the harness act without prompts (codex: --sandbox workspace-write; agy: --dangerously-skip-permissions)")
    p.add_argument("--extra-args", default=None, help="extra argv for the harness (JSON list of strings)")
    p.add_argument("--state-dir", default=str(Path.home() / ".config" / "eve-bridge"),
                   help="where per-session transcript state is kept")
    p.add_argument("--history-chars", type=int, default=6000,
                   help="transcript budget replayed with fresh prompts (default 6000)")
    p.add_argument("--timeout", type=float, default=900.0, help="per-message harness timeout in seconds")
    p.add_argument("--wait", type=float, default=25.0, help="inbox long-poll wait in seconds")
    p.add_argument("--heartbeat", type=float, default=10.0, help="heartbeat interval in seconds")
    p.add_argument("--verbose", action="store_true", help="log each harness invocation")
    p.add_argument("--version", action="version", version="eve-bridge " + BRIDGE_VERSION)
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    return Bridge(args).run()


if __name__ == "__main__":
    sys.exit(main())
