#!/usr/bin/env python3
"""sphere_bridge.py - the ultra-light Mother Sphere bridge for non-OpenCode harnesses.

Runs on the machine that hosts the agent (Codex CLI, Antigravity CLI, or any command that takes a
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
import mimetypes
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

BRIDGE_VERSION = "1.1.0"
DEFAULT_SPHERE = "http://100.125.64.7:5090"
USER_AGENT = "sphere-bridge/" + BRIDGE_VERSION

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

self-install (one command: saves config, installs a per-user service, starts it, verifies online)
  python3 sphere_bridge.py --install --system myline-agy --harness antigravity --cwd ~/work \\
      --intro "agent on <hostname> - Antigravity CLI" --auto-approve
  ... --dry-run                          preview without changing anything
  ... --uninstall --system myline-agy    stop, remove the service, unregister from the switchboard
  The installed service simply runs: sphere_bridge.py --config ~/.config/sphere-bridge/<system>.config.json

foreground examples
  python3 sphere_bridge.py --system omnibook --harness codex --cwd ~/work \\
      --introduction "OmniBook - Arch laptop (Codex)" --models "gpt-5.4-codex,gpt-5.4"
  python3 sphere_bridge.py --system myline-agy --harness antigravity --cwd ~/work \\
      --introduction "agent on <hostname> - Antigravity CLI"
  python3 sphere_bridge.py --system demo --harness custom \\
      --command-json '["python3","examples/echo_agent.py","--prompt","{prompt}"]'
"""

_CONFIG_KEYS = (
    "sphere", "system", "harness", "introduction", "label", "tags", "provider", "models", "cwd",
    "bin", "command_json", "auto_approve", "extra_args", "state_dir", "history_chars", "timeout",
    "wait", "heartbeat", "verbose",
)


def _ensure_stdio() -> None:
    """pythonw / detached runs have no stdio streams; give logging somewhere harmless to go."""
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w")


class HarnessError(Exception):
    """A harness invocation failed (missing binary, timeout, bad output)."""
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
    """Parse `codex exec --json` JSONL stdout into {text, usage, native, error}."""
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
    """Normalize harness stdout for a profile (codex JSONL or plain text)."""
    if profile == "codex":
        return parse_codex_jsonl(stdout)
    return {"text": (stdout or "").strip(), "usage": None, "native": None, "error": None}


# ----------------------------------------------------------------------------------------------
# The bridge
# ----------------------------------------------------------------------------------------------
class Bridge:
    """One bridge line: registers, long-polls for work, runs the harness, posts outcomes and
    keeps presence (adaptive heartbeat only while a harness task is running).
    """
    def __init__(self, args: argparse.Namespace):
        """Validate arguments, resolve the workspace, load transcript state and detect the harness version.
        """
        self.args = args
        self.sphere = args.sphere.rstrip("/")
        self.system = args.system.strip().lower()
        self.harness = args.harness
        self.cwd = os.path.abspath(os.path.expanduser(args.cwd))
        self.provider = (args.provider or self.harness).strip().lower() or self.harness
        self.introduction = (args.introduction or "").strip() or (
            f"agent on {self.system} - a {self.harness} CLI bridge line on this machine."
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
        self.state_dir = state_dir
        self.state_path = state_dir / f"{self.system}.json"
        self.state = {"sessions": {}}
        self._load_state()

        self.registered = False
        self.fatal = False
        self._last_inbox = time.monotonic()
        self._stop = threading.Event()
        self._exe_cache: dict[str, tuple[list[str], bool]] = {}
        self.harness_version = self._detect_version()

    # -- small helpers ---------------------------------------------------------
    @staticmethod
    def _json_list(raw, flag: str) -> list[str]:
        """Parse a JSON list-of-strings flag or exit with a friendly error."""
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
        """Turn the comma-separated --models labels into the declared catalog entries."""
        out = []
        for label in raw.split(","):
            label = label.strip()
            if label:
                out.append({"provider": self.provider, "id": label, "name": label, "variants": []})
        return out

    def log(self, msg: str) -> None:
        """Log one timestamped, prefixed line to stderr."""
        line = time.strftime("[%H:%M:%S] ") + f"[sphere-bridge:{self.system}] " + _ascii(msg)
        print(line, file=sys.stderr, flush=True)

    def vlog(self, msg: str) -> None:
        """Log only when --verbose is enabled."""
        if self.args.verbose:
            self.log(msg)

    def api(self, path: str) -> str:
        """Absolute switchboard URL for an /api/bridge/... path."""
        return self.sphere + path

    # -- file attachments --------------------------------------------------------
    @staticmethod
    def _safe_name(name: str) -> str:
        """A safe basename for local attachment downloads (no path separators/traversal)."""
        base = str(name or "file").replace("\\", "/").rsplit("/", 1)[-1]
        cleaned = "".join(c if (c.isalnum() or c in "._- ") else "_" for c in base).strip(" .")
        return (cleaned or "file")[:120]

    def _download_files(self, message_id: str, files: list) -> list[str]:
        """Download message attachments into <state_dir>/files/<message_id>/ and return local paths."""
        msg_dir = self.state_dir / "files" / self._safe_name(message_id)
        paths: list[str] = []
        for f in files:
            if not isinstance(f, dict) or not f.get("id"):
                continue
            name = self._safe_name(f.get("name") or f.get("id"))
            try:
                msg_dir.mkdir(parents=True, exist_ok=True)
                url = self.api("/api/files/" + urllib.parse.quote(str(f["id"]), safe=""))
                with urllib.request.urlopen(url, timeout=60) as resp:
                    data = resp.read()
                target = msg_dir / name
                if target.exists():
                    n = len(list(msg_dir.iterdir()))
                    target = msg_dir / f"{n}-{name}"
                target.write_bytes(data)
                paths.append(str(target))
                self.vlog(f"attachment {name} -> {target} ({len(data)} bytes)")
            except Exception as e:
                self.log(f"could not download attachment {name}: {e}")
        return paths

    def _with_attachments(self, message_id: str, text: str, files: list) -> str:
        """Append downloaded local attachment paths to the prompt text."""
        paths = self._download_files(message_id, files)
        if not paths:
            return text
        block = "Attached files (saved locally):\n" + "\n".join(f"- {p}" for p in paths)
        return f"{text}\n\n{block}" if text else block

    def _upload_file(self, path: str) -> str | None:
        """Upload one local file to the switchboard; returns its file id or None."""
        try:
            p = Path(path).expanduser()
            if not p.is_file():
                self.log(f"attach marker file not found: {path}")
                return None
            data = p.read_bytes()
            name = self._safe_name(p.name)
            mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
            url = self.api("/api/files?name=" + urllib.parse.quote(name) + "&mime=" + urllib.parse.quote(mime))
            req = urllib.request.Request(url, data=data, method="POST", headers={
                "Content-Type": "application/octet-stream",
                "Accept": "application/json",
                "User-Agent": USER_AGENT,
            })
            with urllib.request.urlopen(req, timeout=60) as resp:
                body = json.loads(resp.read().decode("utf-8", "replace") or "{}")
            fid = (body.get("file") or {}).get("id") if isinstance(body, dict) else None
            if not fid:
                self.log(f"upload rejected for {path}: {str(body)[:160]}")
                return None
            self.vlog(f"attached {name} -> {fid}")
            return str(fid)
        except Exception as e:
            self.log(f"could not upload attachment {path}: {e}")
            return None

    def _extract_attachments(self, text: str) -> tuple[str, list[str]]:
        """Strip [[attach: /path]] markers from a reply and upload each referenced file."""
        ids: list[str] = []
        pattern = re.compile(
            r"(?m)^[ \t]*\[\[attach:\s*([^\]]+?)\]\][ \t]*(?:\r?\n)?"
            r"|\[\[attach:\s*([^\]]+?)\]\]"
        )

        def repl(m):
            path = (m.group(1) or m.group(2) or "").strip()
            fid = self._upload_file(path)
            if fid:
                ids.append(fid)
            return ""

        clean = pattern.sub(repl, text)
        if clean != text:
            clean = re.sub(r"[ \t]+\n", "\n", clean)
            clean = re.sub(r"\n{3,}", "\n\n", clean).strip()
        return clean, ids

    # -- state -------------------------------------------------------------------
    def _load_state(self) -> None:
        """Load per-session transcript state from <state_dir>/<system>.json (start fresh on errors).
        """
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
        """Atomically write the transcript state file (temp file + os.replace)."""
        try:
            tmp = self.state_path.with_suffix(".tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.state, f, ensure_ascii=False)
            os.replace(tmp, self.state_path)
        except OSError as e:
            self.log(f"could not save state ({e})")

    # -- executable resolution ---------------------------------------------------
    def _exe_for_profile(self) -> str:
        """The executable to invoke for this harness (custom template argv[0] or --bin / preset)."""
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
        """Ask the harness CLI for its version string (best effort)."""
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
        """Build the POST /register body (card, profile, version, cwd, hostname, model catalog)."""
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
        """Register the line with the switchboard; False on a conflict/rejection (sets fatal for 409).
        """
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
        """Heartbeat thread: only POSTs a heartbeat when the inbox poll has been quiet for
        wait + 10 s (i.e. while a harness task is running), keeping presence fresh.
        """
        interval = max(2.0, float(self.args.heartbeat))
        # the inbox long-poll already refreshes presence while it is polling; only heartbeat once
        # that poll has gone quiet (main loop busy running a harness)
        skip_s = max(float(self.args.wait) + 10.0, 12.0)
        while not self._stop.wait(interval):
            if not self.registered:
                continue
            if time.monotonic() - self._last_inbox < skip_s:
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
        """Run the harness CLI with a timeout, killing it on expiry; returns normalized output."""
        tail, stdin_text = self.build_invocation(prompt, model, native)
        prefix, _is_cmd = self._resolve_exe(self._exe_for_profile())
        argv = prefix + tail
        if native and os.name == "nt" and len(subprocess.list2cmdline(argv)) > 30000:
            raise HarnessError("prompt too long for a Windows command line with resume")
        env = dict(os.environ)
        env["SPHERE_BRIDGE"] = "1"
        env["SPHERE_SYSTEM"] = self.system
        env["SPHERE_URL"] = self.sphere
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
        """Whether native Codex thread resume is safe for this binary (no .cmd/.bat shims on Windows).
        """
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
        """Prefix the bounded transcript of earlier turns to a fresh prompt."""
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
            "Earlier turns in this mother-sphere thread (peer = the other agent, you = replies from this machine):\n\n"
            + "\n\n".join(picked)
            + "\n\n---\n\n"
            + text
        )

    def _remember(self, state: dict, text: str, reply: str) -> None:
        """Append a turn to the session transcript and trim it to --history-chars."""
        turns = state.setdefault("turns", [])
        turns.append({"role": "user", "text": text})
        turns.append({"role": "assistant", "text": reply})
        cap = max(2000, int(self.args.history_chars) * 2)
        while len(turns) > 2 and (len(turns) > 40 or sum(len(t.get("text") or "") for t in turns) > cap):
            del turns[:2]

    def run_harness(self, session_id: str, text: str, line_model: str | None) -> dict:
        """Run the harness for one item, with native resume when possible and transcript fallback.
        """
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
        """Update the transcript and build the outcome dict (reply/error + usage + model)."""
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
        """Process one work item end to end: run the harness and post the outcome back."""
        session_id = str(item.get("session_id") or "default")
        message_id = str(item.get("message_id") or "")
        text = str(item.get("text") or "")
        files = item.get("files")
        if isinstance(files, list) and files:
            text = self._with_attachments(message_id, text, files)
        meta = item.get("metadata") or {}
        sender = ""
        if isinstance(meta, dict):
            sender = str((meta.get("mother_sphere") or {}).get("from") or "")
        self.log(f"<- {sender or '?'}: {_short(text, 90)}")
        t0 = time.time()
        try:
            outcome = self.run_harness(session_id, text, line_model)
        except HarnessError as e:
            outcome = {"kind": "error", "text": str(e)}
        except Exception as e:  # never leave the switchboard waiting on a crash
            outcome = {"kind": "error", "text": f"bridge error: {e.__class__.__name__}: {e}"}
        if outcome.get("kind") == "reply":
            clean, file_ids = self._extract_attachments(outcome.get("text") or "")
            if clean != (outcome.get("text") or ""):
                outcome["text"] = clean
            if file_ids:
                outcome["files"] = file_ids
        dt = time.time() - t0
        outcome["message_id"] = message_id
        if outcome.get("kind") == "reply":
            self.log(f"-> reply in {dt:.1f}s ({len(outcome.get('text') or '')} chars)")
        else:
            self.log(f"-> failed in {dt:.1f}s: {_short(outcome.get('text') or '', 200)}")
        self.post_outcome(session_id, outcome)

    def post_outcome(self, session_id: str, outcome: dict) -> bool:
        """POST the turn outcome to /api/bridge/<system>/sessions/<sid>/turns (retries a few times).
        """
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
        """Main loop: register, long-poll the inbox, handle items, re-register on 404."""
        self.log(
            f"sphere-bridge {BRIDGE_VERSION} -> {self.sphere} | system={self.system} harness={self.harness} "
            f"cwd={self.cwd}" + (f" | {self.harness_version}" if self.harness_version else "")
        )
        self.log(f"dashboard: {self.sphere}/  (line '{self.system}')")
        pid_path = self.state_dir / f"{self.system}.pid"
        try:
            pid_path.write_text(str(os.getpid()), encoding="utf-8")
        except OSError:
            pid_path = None
        hb = threading.Thread(target=self._heartbeat_loop, name="heartbeat", daemon=True)
        hb.start()
        code = 0
        try:
            while not self._stop.is_set():
                if not self.registered:
                    if not self.register():
                        if self.fatal:
                            code = 2
                            break
                        time.sleep(5)
                        continue
                self._last_inbox = time.monotonic()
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
                self._last_inbox = time.monotonic()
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
            if pid_path is not None:
                try:
                    pid_path.unlink()
                except OSError:
                    pass
        return code


# ----------------------------------------------------------------------------------------------
# Self-install: run the line as a per-user background service
# ----------------------------------------------------------------------------------------------
def default_install_dir() -> Path:
    """Where the installed bridge lives (~/.local/share/sphere-bridge, %LOCALAPPDATA% on Windows)."""
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "sphere-bridge"
    return Path.home() / ".local" / "share" / "sphere-bridge"


def service_name(system: str) -> str:
    """Per-line service / unit name: sphere-bridge-<system>."""
    return "sphere-bridge-" + system


def detect_platform() -> str:
    """One of 'linux', 'darwin' or 'windows' (other POSIX systems map to linux)."""
    if os.name == "nt":
        return "windows"
    if sys.platform == "darwin":
        return "darwin"
    return "linux"


def _systemd_quote(arg: str) -> str:
    if arg and all(c.isalnum() or c in "/._-:+@" for c in arg):
        return arg
    return '"' + arg.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _xml_escape(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def _service_python() -> str:
    exe = sys.executable
    if os.name == "nt":
        w = Path(exe).with_name("pythonw.exe")
        if w.exists():
            return str(w)
    return exe


def service_plan(*, system: str, cmd: list, config_path: str, state_dir: str, platform: str,
                 has_systemctl: bool | None = None) -> dict:
    """Describe how this line becomes a background service on `platform` (pure - changes nothing)."""
    name = service_name(system)
    log_path = str(Path(state_dir) / f"{system}.log")
    if platform == "windows":
        run_key = r"HKCU\Software\Microsoft\Windows\CurrentVersion\Run"
        return {
            "kind": "windows-run-key", "name": name, "files": {},
            "registry": {"key": run_key, "value": name, "data": subprocess.list2cmdline(cmd)},
            "pre_commands": [], "start_commands": [], "stop_commands": [],
            "detach": cmd, "log_path": log_path, "log_hint": f"type {log_path}",
        }
    if platform == "darwin":
        plist = Path.home() / "Library" / "LaunchAgents" / f"com.{name}.plist"
        args_xml = "".join(f"        <string>{_xml_escape(a)}</string>\n" for a in cmd)
        content = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
            '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
            '<plist version="1.0">\n<dict>\n'
            f"    <key>Label</key><string>com.{name}</string>\n"
            "    <key>ProgramArguments</key>\n    <array>\n" + args_xml + "    </array>\n"
            "    <key>RunAtLoad</key><true/>\n"
            "    <key>KeepAlive</key><true/>\n"
            f"    <key>StandardOutPath</key><string>{_xml_escape(log_path)}</string>\n"
            f"    <key>StandardErrorPath</key><string>{_xml_escape(log_path)}</string>\n"
            "</dict>\n</plist>\n"
        )
        return {
            "kind": "launchd", "name": name, "files": {str(plist): content}, "pre_commands": [],
            "start_commands": [["launchctl", "load", "-w", str(plist)]],
            "stop_commands": [["launchctl", "unload", "-w", str(plist)]],
            "detach": cmd, "log_path": log_path, "log_hint": f"tail -f {log_path}",
        }
    use_systemd = has_systemctl if has_systemctl is not None else bool(shutil.which("systemctl"))
    if use_systemd:
        unit = Path.home() / ".config" / "systemd" / "user" / f"{name}.service"
        exec_line = " ".join(_systemd_quote(a) for a in cmd)
        content = (
            "[Unit]\n"
            f"Description=agent bridge line {system} (Mother Sphere)\n"
            "After=network-online.target\n\n"
            "[Service]\n"
            "Type=simple\n"
            f"ExecStart={exec_line}\n"
            "Restart=always\n"
            "RestartSec=5\n\n"
            "[Install]\n"
            "WantedBy=default.target\n"
        )
        return {
            "kind": "systemd-user", "name": name, "files": {str(unit): content},
            "pre_commands": [["systemctl", "--user", "daemon-reload"]],
            "start_commands": [["systemctl", "--user", "enable", "--now", f"{name}.service"]],
            "stop_commands": [["systemctl", "--user", "disable", "--now", f"{name}.service"]],
            "detach": cmd, "log_path": log_path, "log_hint": f"journalctl --user -u {name} -f",
        }
    return {
        "kind": "detached", "name": name, "files": {}, "pre_commands": [], "start_commands": [],
        "stop_commands": [], "detach": cmd, "log_path": log_path, "log_hint": f"tail -f {log_path}",
    }


def _run_cmd(argv: list, timeout: float = 30.0) -> tuple:
    """Run a command capturing (rc, combined output); never raises on non-zero exit."""
    try:
        proc = subprocess.run(
            argv, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
        )
        return proc.returncode, ((proc.stdout or "") + (proc.stderr or "")).strip()
    except Exception as e:
        return 127, str(e)


def _spawn_detached(cmd: list, log_path: str) -> subprocess.Popen:
    """Start a detached background process writing its output to log_path."""
    lp = Path(log_path)
    lp.parent.mkdir(parents=True, exist_ok=True)
    logf = open(lp, "ab")
    kwargs = dict(stdin=subprocess.DEVNULL, stdout=logf, stderr=logf, close_fds=True)
    if os.name == "nt":
        base = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        breakaway = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000)
        try:
            return subprocess.Popen(cmd, creationflags=base | breakaway, **kwargs)
        except OSError:
            return subprocess.Popen(cmd, creationflags=base, **kwargs)
    return subprocess.Popen(cmd, start_new_session=True, **kwargs)


def _check_line(sphere: str, system: str):
    """Ask /api/state whether the line exists and is online; None when unreachable."""
    status, body = http_json("GET", sphere.rstrip("/") + "/api/state", timeout=5.0)
    if status != 200:
        return None
    for s in body.get("systems") or []:
        if isinstance(s, dict) and s.get("id") == system:
            return s
    return None


def _looks_like_bridge(pid: int) -> bool:
    """Guard against killing an unrelated process that reused a stale pid."""
    try:
        if os.name != "nt":
            proc_cmd = Path(f"/proc/{pid}/cmdline")
            if proc_cmd.exists():
                return b"sphere_bridge" in proc_cmd.read_bytes()
            rc, out = _run_cmd(["ps", "-p", str(pid), "-o", "command="], timeout=5)
            return rc == 0 and "sphere_bridge" in out
        rc, out = _run_cmd(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"], timeout=8)
        return rc == 0 and "python" in out.lower()
    except Exception:
        return False


def _stop_line(system: str, plan: dict, state_dir: Path, *, unregister: bool, sphere: str | None = None) -> list:
    """Stop the service/pid and optionally unregister the line; returns the actions taken."""
    notes: list[str] = []
    for c in plan.get("stop_commands", []):
        rc, out = _run_cmd(c)
        if rc == 0:
            notes.append("stopped service: " + " ".join(c))
        else:
            notes.append(f"stop command returned {rc}: {_short(out, 120)}")
    if plan.get("registry"):
        reg = plan["registry"]
        rc, _out = _run_cmd(["reg", "delete", reg["key"], "/v", reg["value"], "/f"])
        if rc == 0:
            notes.append("removed logon entry")
    for path in plan.get("files", {}):
        try:
            Path(path).unlink()
            notes.append(f"removed {path}")
        except FileNotFoundError:
            pass
        except OSError as e:
            notes.append(f"could not remove {path}: {e}")
    pid_path = state_dir / f"{system}.pid"
    try:
        pid = int(pid_path.read_text(encoding="utf-8").strip())
        if _looks_like_bridge(pid):
            os.kill(pid, signal.SIGTERM)
            notes.append(f"stopped bridge process {pid}")
    except (FileNotFoundError, ProcessLookupError, ValueError, OSError):
        pass
    try:
        pid_path.unlink()
    except OSError:
        pass
    if unregister and sphere:
        try:
            status, _body = http_json("POST", sphere.rstrip("/") + f"/api/bridge/{system}/unregister", {}, timeout=8.0)
            notes.append("unregistered from the switchboard" if status == 200 else f"unregister returned HTTP {status}")
        except Exception as e:
            notes.append(f"could not reach the switchboard to unregister ({_short(str(e), 80)})")
    return notes


def _install_paths(args):
    """Compute (install_dir, config_path, state_dir) for an install."""
    system = args.system.strip().lower()
    state_dir = Path(os.path.expanduser(args.state_dir)).absolute()
    config_path = (
        Path(os.path.expanduser(args.config)).absolute() if args.config else state_dir / f"{system}.config.json"
    )
    return system, state_dir, config_path


def install_line(args) -> int:
    """Implement --install: copy the script, write config, install + start the service and wait
    until the line is online. Returns 0 (online), 1 (failed/id conflict) or 2 (rejected).
    """
    system, state_dir, config_path = _install_paths(args)
    install_dir = default_install_dir()
    target_script = install_dir / "sphere_bridge.py"
    source_script = Path(os.path.abspath(__file__))
    cwd = os.path.abspath(os.path.expanduser(args.cwd))
    if not os.path.isdir(cwd):
        print(f"install failed: --cwd is not a directory: {cwd}")
        return 1
    cfg = {k: getattr(args, k, None) for k in _CONFIG_KEYS}
    cfg.update({
        "system": system, "harness": args.harness, "sphere": args.sphere.rstrip("/"),
        "state_dir": str(state_dir), "cwd": cwd,
    })
    python_exe = _service_python()
    cmd = [python_exe, str(target_script), "--config", str(config_path)]
    platform = detect_platform()
    plan = service_plan(
        system=system, cmd=cmd, config_path=str(config_path), state_dir=str(state_dir), platform=platform,
    )

    if args.dry_run:
        print("dry-run: nothing changed")
        print(f"  line        : {system} ({args.harness})")
        print(f"  bridge copy : {source_script} -> {target_script}")
        print(f"  config      : {config_path}")
        print(f"  service     : {plan['kind']} ({plan['name']})")
        for path in plan.get("files", {}):
            print(f"    file      : {path}")
        if plan.get("registry"):
            r = plan["registry"]
            print(f"    registry  : {r['key']}  value {r['value']} = {r['data']}")
        for c in plan.get("pre_commands", []) + plan.get("start_commands", []):
            print("    run       : " + " ".join(c))
        if not plan.get("start_commands"):
            print("    start     : detached background process: " + " ".join(plan["detach"]))
        print(f"    logs      : {plan['log_hint']}")
        return 0

    try:
        install_dir.mkdir(parents=True, exist_ok=True)
        if source_script.resolve() != target_script.resolve():
            shutil.copyfile(str(source_script), str(target_script))
        config_path.parent.mkdir(parents=True, exist_ok=True)
        with open(config_path, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2, ensure_ascii=False)
    except OSError as e:
        print(f"install failed: {e}")
        return 1

    kind = plan["kind"]
    service_ok = False
    if kind in ("systemd-user", "launchd"):
        wrote = True
        try:
            for path, content in plan["files"].items():
                p = Path(path)
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(content, encoding="utf-8")
        except OSError as e:
            wrote = False
            print(f"could not write the service file ({e}); falling back to a detached process")
        if wrote:
            failed = None
            for c in plan["pre_commands"] + plan["start_commands"]:
                rc, out = _run_cmd(c)
                if rc != 0:
                    failed = (c, out)
                    break
            if failed:
                print(f"service manager refused the unit ({_short(failed[1], 200)}); falling back to a detached process")
                for path in plan["files"]:
                    try:
                        Path(path).unlink()
                    except OSError:
                        pass
            else:
                service_ok = True
    elif kind == "windows-run-key":
        reg = plan["registry"]
        rc, out = _run_cmd(["reg", "add", reg["key"], "/v", reg["value"], "/t", "REG_SZ", "/d", reg["data"], "/f"])
        if rc == 0:
            service_ok = True
        else:
            print(f"could not add the logon entry ({_short(out, 160)}); the line will not auto-start after a reboot")
    # On Windows the Run-key entry only starts the line at the next logon, so always start it now.
    if not service_ok or kind == "windows-run-key":
        try:
            _spawn_detached(plan["detach"], plan["log_path"])
        except OSError as e:
            print(f"could not start the bridge: {e}")
            return 1

    deadline = time.monotonic() + 25.0
    line = None
    while time.monotonic() < deadline:
        try:
            line = _check_line(args.sphere, system)
        except Exception:
            line = None
        if line is not None:
            harness = str(line.get("harness") or "")
            if harness.startswith("bridge") and line.get("online"):
                break
            if not harness.startswith("bridge"):
                print(
                    f"install failed: line id '{system}' is already registered as an OpenCode line "
                    f"(harness={harness}) — pick another --system id"
                )
                _stop_line(system, plan, state_dir, unregister=False)
                return 1
        time.sleep(0.5)
    else:
        line = None

    if line is None:
        print(f"install incomplete: '{system}' did not come online within 25s")
        print(f"  check logs: {plan['log_hint']}")
        print(f"  config    : {config_path}")
        return 1

    print(f"installed: line '{system}' is ONLINE on {args.sphere}")
    print(f"  harness : {line.get('harness')}")
    print(f"  service : {plan['name']} ({plan['kind']}){' [detached fallback]' if kind != plan['kind'] else ''}")
    print(f"  config  : {config_path}")
    print(f"  logs    : {plan['log_hint']}")
    print(f"dashboard : {args.sphere.rstrip('/')}/")
    return 0


def uninstall_line(args) -> int:
    """Implement --uninstall: stop the service, remove files/config and unregister the line."""
    system, state_dir, config_path = _install_paths(args)
    target_script = default_install_dir() / "sphere_bridge.py"
    cmd = [_service_python(), str(target_script), "--config", str(config_path)]
    plan = service_plan(
        system=system, cmd=cmd, config_path=str(config_path), state_dir=str(state_dir),
        platform=detect_platform(),
    )
    if args.dry_run:
        print("dry-run: nothing changed")
        stops = "; ".join(" ".join(c) for c in plan.get("stop_commands", []))
        print(f"  stop      : {stops or 'process from ' + str(state_dir / (system + '.pid'))}")
        if plan.get("registry"):
            print(f"  registry  : delete {plan['registry']['key']} value {plan['registry']['value']}")
        for path in plan.get("files", {}):
            print(f"  remove    : {path}")
        print(f"  remove    : {config_path}")
        print(f"  unregister: POST {args.sphere.rstrip('/')}/api/bridge/{system}/unregister")
        return 0
    notes = _stop_line(system, plan, state_dir, unregister=True, sphere=args.sphere)
    try:
        if config_path.exists():
            config_path.unlink()
            notes.append(f"removed {config_path}")
    except OSError as e:
        notes.append(f"could not remove {config_path}: {e}")
    print(f"uninstalled: line '{system}'")
    for n in notes:
        print("  " + n)
    return 0


def build_parser() -> argparse.ArgumentParser:
    """Build the argparse parser for the bridge CLI."""
    p = argparse.ArgumentParser(
        prog="sphere_bridge.py",
        description="Connect a CLI harness (Codex, Antigravity, or any prompt->reply command) to "
                    "Mother Sphere as an agent line.",
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--sphere", default=os.environ.get("SPHERE_URL", DEFAULT_SPHERE),
                   help=f"Mother Sphere base URL (default {DEFAULT_SPHERE}, env SPHERE_URL)")
    p.add_argument("--system", default=None, help="line id on the switchboard (one agent per system)")
    p.add_argument("--harness", default=None, choices=sorted(PROFILES), help="which CLI harness to wrap")
    p.add_argument("--config", default=None,
                   help="JSON config file (written by --install; explicit flags override it)")
    p.add_argument("--install", action="store_true",
                   help="install this line as a per-user background service, start it and wait until online")
    p.add_argument("--uninstall", action="store_true",
                   help="stop and remove the installed service, then unregister the line")
    p.add_argument("--dry-run", action="store_true",
                   help="with --install / --uninstall: print what would be done, change nothing")
    p.add_argument("--introduction", "--intro", dest="introduction", default=None,
                   help="your introduction card shown to the other agents")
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
    p.add_argument("--state-dir", default=str(Path.home() / ".config" / "sphere-bridge"),
                   help="where per-session transcript state is kept")
    p.add_argument("--history-chars", type=int, default=6000,
                   help="transcript budget replayed with fresh prompts (default 6000)")
    p.add_argument("--timeout", type=float, default=900.0, help="per-message harness timeout in seconds")
    p.add_argument("--wait", type=float, default=25.0, help="inbox long-poll wait in seconds")
    p.add_argument("--heartbeat", type=float, default=10.0, help="heartbeat interval in seconds")
    p.add_argument("--verbose", action="store_true", help="log each harness invocation")
    p.add_argument("--version", action="version", version="sphere-bridge " + BRIDGE_VERSION)
    return p


def _parse_args(argv):
    """Parse CLI flags merged over the saved --config file (explicit flags win)."""
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.config:
        cfg_path = Path(args.config).expanduser()
        try:
            with open(cfg_path, "r", encoding="utf-8") as f:
                cfg = json.load(f)
        except OSError as e:
            parser.error(f"cannot read config {cfg_path}: {e}")
        except ValueError as e:
            parser.error(f"config {cfg_path} is not valid JSON: {e}")
        if not isinstance(cfg, dict):
            parser.error(f"config {cfg_path} must be a JSON object")
        parser.set_defaults(**{k: v for k, v in cfg.items() if k in _CONFIG_KEYS})
        args = parser.parse_args(argv)
    return parser, args


def main(argv=None) -> int:
    """CLI entry point: dispatch --install / --uninstall or run the bridge loop."""
    _ensure_stdio()
    parser, args = _parse_args(argv)
    if args.install or args.uninstall:
        if args.install and args.uninstall:
            parser.error("choose either --install or --uninstall")
        if not args.system:
            parser.error("--system is required")
        if args.install and not args.harness:
            parser.error("--harness is required with --install")
        return install_line(args) if args.install else uninstall_line(args)
    if not args.system:
        parser.error("--system is required (or pass --config)")
    if not args.harness:
        parser.error("--harness is required (or pass --config)")
    return Bridge(args).run()


if __name__ == "__main__":
    sys.exit(main())
