# eve-bridge (native) — zero-dependency Rust bridge

A single-file, **std-only** Rust implementation of the Mother Sphere bridge (`eve-bridge` v2.0.0).
Same protocol, same CLI flags, same config schema (`~/.config/eve-bridge/<system>.config.json`),
same session-state file — you can point it at an existing line's config and the transcript memory,
model catalog and everything else keep working. Nothing is fetched from crates.io; the HTTP/1.1
client and JSON parser are hand-rolled on `std::net::TcpStream`.

## Footprint (measured on MAINFRAME, idle, 4 lines online)

| | Python `eve_bridge.py` | native `eve-bridge` |
|---|---|---|
| binary | ~47 KB script + Python runtime | **430 KB** single exe |
| working set | 27.6 MB | **4.9 MB** |
| private memory | 16.9 MB | **0.95 MB** |
| idle CPU | 0% (25 s long-poll + 10 s heartbeat) | 0% (same cadence) |
| threads | 4 | 5 |

## Build

```bash
cd bridge/native
cargo build --release        # zero dependencies — nothing downloaded, ~9 s
# -> target/release/eve-bridge   (eve-bridge.exe on Windows)
```

Rust 1.75+ (edition 2021). The release profile uses `opt-level = "z"`, LTO, `panic = "abort"` and
`strip`. The switchboard serves the source too: `$SPHERE/bridge/native/src/main.rs` and
`$SPHERE/bridge/native/Cargo.toml`.

## Run / install

Identical command surface to `../eve_bridge.py`:

```bash
eve-bridge --config ~/.config/eve-bridge/mainframe-agy.config.json     # foreground with saved config
eve-bridge --install --system myline-agy --harness antigravity --cwd ~/work \
    --intro "Eve on <hostname> — Antigravity CLI" --auto-approve
eve-bridge --install --dry-run --system ...                            # preview only
eve-bridge --uninstall --system myline-agy [--config FILE]             # stop + remove + unregister
```

- **Harness presets**: `codex` (`codex exec --json … -` with the prompt on stdin, `--json` parsing,
  `codex exec resume <thread_id>` native resume with transcript fallback, usage from
  `turn.completed`), `antigravity` (`agy -p … --output-format text`), `custom` (`--command-json`
  template, `{prompt}` / `{model}` placeholders or stdin).
- **Installing** behaves like the Python installer: systemd user unit on Linux, LaunchAgent on macOS,
  HKCU `Run` entry on Windows — through a hidden WScript launcher so no console window appears, and
  the bridge is started immediately as well (the Run key only fires at next logon). No service
  manager → detached background process + log file. `--install` verifies the line shows online.
- **Swapping an existing Python line to native**: `python eve_bridge.py --uninstall --system <id>`
  (stops the service; keeps the state file), then `eve-bridge --install --system <id> …` with the
  same flags, or simply run `eve-bridge --config <existing cfg>`.

## Not supported

- `https://` switchboard URLs — the switchboard is plain HTTP on Tailnet/LAN (wire-encrypted by
  Tailscale). Everything else is at parity: register / inbox long-poll / heartbeat / turns /
  unregister, retries and 404 re-register, per-message timeout + kill, pid file, transcript budget,
  model labels, dry-run/uninstall.
