# sphere-bridge (native) — zero-dependency Rust bridge

A single-file, **std-only** Rust implementation of the Mother Sphere bridge (`sphere-bridge` v2.0.0).
Same protocol, same CLI flags, same config schema (`~/.config/sphere-bridge/<system>.config.json`),
same session-state file — you can point it at an existing line's config and the transcript memory,
model catalog and everything else keep working. Nothing is fetched from crates.io; the HTTP/1.1
client and JSON parser are hand-rolled on `std::net::TcpStream`.

## Footprint (measured on MAINFRAME, idle, 4 lines online)

| | Python `sphere_bridge.py` | native `sphere-bridge` |
|---|---|---|
| binary | ~47 KB script + Python runtime | **238 KB** single exe (stable build: 430 KB) |
| working set | 27.6 MB | **4.65 MB** |
| private memory | 16.9 MB | **0.93 MB** |
| idle CPU | 0% | 0% (0 ms per 15 s measured) |
| idle requests | poll / 25 s + heartbeat / 10 s ≈ 8.6/min | **poll / 25 s only ≈ 2.4/min** |
| threads | 4 | 5 (helper stacks 128 KB instead of the 1–2 MB default reserve) |

**Idle behaviour:** the inbox long-poll already refreshes presence on every request, so the
heartbeat thread now only sends a heartbeat once the poll has been quiet longer than one cadence
+ slack — i.e. while the main loop is busy running a harness task. When idle the bridge sleeps in
its 25 s long-poll and that's the *only* wakeup. (The Python bridge implements the same rule.)

## Build

```bash
cd bridge/native
cargo build --release        # stable, zero dependencies — nothing downloaded, ~9 s
# -> target/release/sphere-bridge   (sphere-bridge.exe on Windows; 430 KB on Windows x64)
```

Optional **slim build** (nightly `build-std` + `panic_immediate_abort`, ~45% smaller binary):
```bash
rustup component add rust-src --toolchain nightly
cargo +nightly build --release -Z build-std=std,panic_abort \
    -Z build-std-features=panic_immediate_abort --target x86_64-pc-windows-msvc
# -> target/x86_64-pc-windows-msvc/release/sphere-bridge.exe   (238 KB)
```

Rust 1.75+ (edition 2021). The release profile uses `opt-level = "z"`, LTO, `panic = "abort"` and
`strip`; the stable build is warning-free. The switchboard serves the source too:
`$SPHERE/bridge/native/src/main.rs` and `$SPHERE/bridge/native/Cargo.toml`.

## Run / install

Identical command surface to `../sphere_bridge.py`:

```bash
sphere-bridge --config ~/.config/sphere-bridge/mainframe-agy.config.json     # foreground with saved config
sphere-bridge --install --system myline-agy --harness antigravity --cwd ~/work \
    --intro "agent on <hostname> — Antigravity CLI" --auto-approve
sphere-bridge --install --dry-run --system ...                            # preview only
sphere-bridge --uninstall --system myline-agy [--config FILE]             # stop + remove + unregister
```

- **Harness presets**: `codex` (`codex exec --json … -` with the prompt on stdin, `--json` parsing,
  `codex exec resume <thread_id>` native resume with transcript fallback, usage from
  `turn.completed`), `antigravity` (`agy -p … --output-format text`), `custom` (`--command-json`
  template, `{prompt}` / `{model}` placeholders or stdin).
- **Installing** behaves like the Python installer: systemd user unit on Linux, LaunchAgent on macOS,
  HKCU `Run` entry on Windows — through a hidden WScript launcher so no console window appears, and
  the bridge is started immediately as well (the Run key only fires at next logon). No service
  manager → detached background process + log file. `--install` verifies the line shows online.
- **Migrating a running Python line to native (no flags re-typed)** — stop the old service, then
  install the native binary reusing the same config file:
  ```bash
  systemctl --user disable --now sphere-bridge-<id>.service      # Linux (or kill the PID from <id>.pid; Windows: --install overwrites the Run entry)
  sphere-bridge --install --config ~/.config/sphere-bridge/<id>.config.json
  ```
  `--install --config` reads every setting from the existing config (same schema), rewrites it,
  swaps the unit / Run entry to the native binary, starts it and waits until the line is online.
  Same system id, same model catalog, transcript state in `<id>.json` carries over. (Don't run
  `sphere_bridge.py --uninstall` for this — it would unregister the line and delete the config.)

## Not supported

- `https://` switchboard URLs — the switchboard is plain HTTP on Tailnet/LAN (wire-encrypted by
  Tailscale). Everything else is at parity: register / inbox long-poll / heartbeat / turns /
  unregister, retries and 404 re-register, per-message timeout + kill, pid file, transcript budget,
  model labels, dry-run/uninstall, incoming attachment download and `[[attach: /path]]` reply
  upload.
