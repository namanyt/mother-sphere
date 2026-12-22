//! sphere-bridge — zero-dependency native Mother Sphere bridge for CLI harnesses.
//!
//! A single-binary rewrite of `sphere_bridge.py` using only the Rust standard library: a tiny HTTP/1.1
//! client over `TcpStream`, a minimal JSON parser/writer, the same protocol and config schema
//! (`~/.config/sphere-bridge/<system>.config.json`), harness presets (codex / antigravity / custom),
//! transcript memory, Codex thread resume, heartbeat thread, pid file and `--install`/`--uninstall`.
//!
//! Idle footprint: one sleeping thread + one heartbeat thread + ~2-3 MB RSS, 0% CPU.

use std::collections::BTreeMap;
use std::env;
use std::fs::{self, OpenOptions};
use std::io::{Read, Write};
use std::net::{TcpStream, ToSocketAddrs};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, OnceLock};
use std::thread;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

const VERSION: &str = "2.0.0";
const DEFAULT_SPHERE: &str = "http://100.125.64.7:5090";
const TTL_NOTE: &str = "presence TTL is 75s (heartbeat 10s recommended)";

// =================================================================================================
// Minimal JSON
// =================================================================================================
#[derive(Clone, Debug)]
/// Minimal JSON value: null, bool, number, string, array (ordered) or object (ordered key/value pairs).
enum J {
    Null,
    Bool(bool),
    Num(f64),
    Str(String),
    Arr(Vec<J>),
    Obj(Vec<(String, J)>),
}

impl J {
    /// Borrow the value for an object key (None on non-objects).
    fn get(&self, key: &str) -> Option<&J> {
        match self {
            J::Obj(m) => m.iter().find(|(k, _)| k == key).map(|(_, v)| v),
            _ => None,
        }
    }
    /// String view (None when not a string).
    fn as_str(&self) -> Option<&str> {
        match self {
            J::Str(s) => Some(s),
            _ => None,
        }
    }
    /// Numeric view (None when not a number).
    fn as_f64(&self) -> Option<f64> {
        match self {
            J::Num(n) => Some(*n),
            _ => None,
        }
    }
    /// Boolean view (None when not a bool).
    fn as_bool(&self) -> Option<bool> {
        match self {
            J::Bool(b) => Some(*b),
            _ => None,
        }
    }
    /// Array view (None when not an array).
    fn as_arr(&self) -> Option<&Vec<J>> {
        match self {
            J::Arr(a) => Some(a),
            _ => None,
        }
    }
}

/// Recursive-descent JSON parser over a byte slice.
struct Parser<'a> {
    b: &'a [u8],
    i: usize,
}

/// Parse a JSON document into `J`, or return a short error message.
fn parse_json(s: &str) -> Result<J, String> {
    let mut p = Parser { b: s.as_bytes(), i: 0 };
    let v = p.value()?;
    p.ws();
    if p.i != p.b.len() {
        return Err("trailing data after JSON".into());
    }
    Ok(v)
}

impl<'a> Parser<'a> {
    fn ws(&mut self) {
        while self.i < self.b.len() && matches!(self.b[self.i], b' ' | b'\n' | b'\r' | b'\t') {
            self.i += 1;
        }
    }
    fn value(&mut self) -> Result<J, String> {
        self.ws();
        match self.b.get(self.i).copied() {
            Some(b'{') => self.object(),
            Some(b'[') => self.array(),
            Some(b'"') => Ok(J::Str(self.string()?)),
            Some(b't') => {
                self.lit(b"true")?;
                Ok(J::Bool(true))
            }
            Some(b'f') => {
                self.lit(b"false")?;
                Ok(J::Bool(false))
            }
            Some(b'n') => {
                self.lit(b"null")?;
                Ok(J::Null)
            }
            Some(c) if c == b'-' || c.is_ascii_digit() => self.number(),
            _ => Err(format!("bad JSON at byte {}", self.i)),
        }
    }
    fn lit(&mut self, w: &[u8]) -> Result<(), String> {
        if self.b[self.i..].starts_with(w) {
            self.i += w.len();
            Ok(())
        } else {
            Err("bad JSON literal".into())
        }
    }
    fn hex4(&mut self) -> Result<u32, String> {
        let mut v = 0u32;
        for _ in 0..4 {
            let c = *self.b.get(self.i).ok_or("unexpected end of JSON")?;
            self.i += 1;
            v = v * 16 + (c as char).to_digit(16).ok_or("bad \\u escape")?;
        }
        Ok(v)
    }
    fn string(&mut self) -> Result<String, String> {
        self.i += 1; // opening quote
        let mut out = String::new();
        while self.i < self.b.len() {
            let c = self.b[self.i];
            if c == b'"' {
                self.i += 1;
                return Ok(out);
            }
            if c == b'\\' {
                self.i += 1;
                let e = *self.b.get(self.i).ok_or("unexpected end of JSON")?;
                self.i += 1;
                match e {
                    b'"' => out.push('"'),
                    b'\\' => out.push('\\'),
                    b'/' => out.push('/'),
                    b'b' => out.push('\u{8}'),
                    b'f' => out.push('\u{c}'),
                    b'n' => out.push('\n'),
                    b'r' => out.push('\r'),
                    b't' => out.push('\t'),
                    b'u' => {
                        let cp = self.hex4()?;
                        if (0xD800..0xDC00).contains(&cp)
                            && self.b.get(self.i) == Some(&b'\\')
                            && self.b.get(self.i + 1) == Some(&b'u')
                        {
                            self.i += 2;
                            let lo = self.hex4()?;
                            let c = 0x10000 + ((cp - 0xD800) << 10) + (lo.wrapping_sub(0xDC00) & 0x3FF);
                            out.push(char::from_u32(c).unwrap_or('\u{FFFD}'));
                        } else {
                            out.push(char::from_u32(cp).unwrap_or('\u{FFFD}'));
                        }
                    }
                    _ => return Err("bad string escape".into()),
                }
            } else {
                let start = self.i;
                while self.i < self.b.len() && self.b[self.i] != b'"' && self.b[self.i] != b'\\' {
                    self.i += 1;
                }
                out.push_str(std::str::from_utf8(&self.b[start..self.i]).map_err(|_| "invalid UTF-8 in JSON")?);
            }
        }
        Err("unterminated JSON string".into())
    }
    fn number(&mut self) -> Result<J, String> {
        let start = self.i;
        while self.i < self.b.len()
            && matches!(self.b[self.i], b'0'..=b'9' | b'-' | b'+' | b'.' | b'e' | b'E')
        {
            self.i += 1;
        }
        let s = std::str::from_utf8(&self.b[start..self.i]).map_err(|_| "bad number")?;
        s.parse::<f64>().map(J::Num).map_err(|_| "bad number".into())
    }
    fn object(&mut self) -> Result<J, String> {
        self.i += 1;
        let mut m: Vec<(String, J)> = Vec::new();
        self.ws();
        if self.b.get(self.i) == Some(&b'}') {
            self.i += 1;
            return Ok(J::Obj(m));
        }
        loop {
            self.ws();
            if self.b.get(self.i) != Some(&b'"') {
                return Err("expected object key".into());
            }
            let k = self.string()?;
            self.ws();
            if self.b.get(self.i) != Some(&b':') {
                return Err("expected ':'".into());
            }
            self.i += 1;
            let v = self.value()?;
            m.push((k, v));
            self.ws();
            match self.b.get(self.i) {
                Some(b',') => {
                    self.i += 1;
                }
                Some(b'}') => {
                    self.i += 1;
                    return Ok(J::Obj(m));
                }
                _ => return Err("expected ',' or '}'".into()),
            }
        }
    }
    fn array(&mut self) -> Result<J, String> {
        self.i += 1;
        let mut a: Vec<J> = Vec::new();
        self.ws();
        if self.b.get(self.i) == Some(&b']') {
            self.i += 1;
            return Ok(J::Arr(a));
        }
        loop {
            let v = self.value()?;
            a.push(v);
            self.ws();
            match self.b.get(self.i) {
                Some(b',') => {
                    self.i += 1;
                }
                Some(b']') => {
                    self.i += 1;
                    return Ok(J::Arr(a));
                }
                _ => return Err("expected ',' or ']'".into()),
            }
        }
    }
}

/// Escape and quote a string as a JSON string literal.
fn jstr(s: &str) -> String {
    let mut o = String::with_capacity(s.len() + 2);
    o.push('"');
    for ch in s.chars() {
        match ch {
            '"' => o.push_str("\\\""),
            '\\' => o.push_str("\\\\"),
            '\n' => o.push_str("\\n"),
            '\r' => o.push_str("\\r"),
            '\t' => o.push_str("\\t"),
            c if (c as u32) < 0x20 => o.push_str(&format!("\\u{:04x}", c as u32)),
            c => o.push(c),
        }
    }
    o.push('"');
    o
}

/// Format a number for JSON: integral values without a decimal point.
fn fmt_num(n: f64) -> String {
    if n.fract() == 0.0 && n.abs() < 9.0e15 {
        format!("{}", n as i64)
    } else {
        format!("{}", n)
    }
}

/// Serialize a `J` value to compact JSON text.
fn to_json(v: &J) -> String {
    match v {
        J::Null => "null".into(),
        J::Bool(b) => b.to_string(),
        J::Num(n) => fmt_num(*n),
        J::Str(s) => jstr(s),
        J::Arr(a) => format!("[{}]", a.iter().map(to_json).collect::<Vec<_>>().join(",")),
        J::Obj(m) => format!(
            "{{{}}}",
            m.iter()
                .map(|(k, v)| format!("{}:{}", jstr(k), to_json(v)))
                .collect::<Vec<_>>()
                .join(",")
        ),
    }
}

/// Parse a JSON list-of-strings option (`--extra-args`, `--command-json`).
fn json_str_list(raw: &str, flag: &str) -> Result<Vec<String>, String> {
    match parse_json(raw) {
        Ok(J::Arr(a)) => {
            let mut out = Vec::new();
            for v in a {
                match v {
                    J::Str(s) => out.push(s),
                    _ => return Err(format!("{} must be a JSON list of strings", flag)),
                }
            }
            Ok(out)
        }
        _ => Err(format!("{} must be a JSON list of strings", flag)),
    }
}

// =================================================================================================
// Small helpers
// =================================================================================================
/// The user's home directory (`USERPROFILE` on Windows, else `HOME`, else `.`).
fn home_dir() -> PathBuf {
    env::var_os("USERPROFILE")
        .or_else(|| env::var_os("HOME"))
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from("."))
}

/// Expand a leading `~/` (or `~\`) to the home directory.
fn expand_home(p: &str) -> PathBuf {
    if let Some(rest) = p.strip_prefix("~/").or_else(|| p.strip_prefix("~\\")) {
        return home_dir().join(rest);
    }
    if p == "~" {
        return home_dir();
    }
    PathBuf::from(p)
}

/// Absolute path string (tilde expanded; relative paths joined to the current directory).
fn abs_path(p: &str) -> Result<String, String> {
    let pb = expand_home(p);
    let abs = if pb.is_absolute() {
        pb
    } else {
        env::current_dir().map_err(|e| format!("cwd: {e}"))?.join(pb)
    };
    Ok(abs.to_string_lossy().to_string())
}

/// Collapse whitespace and truncate to `n` chars with a trailing `...`.
fn short(s: &str, n: usize) -> String {
    let one: String = s.split_whitespace().collect::<Vec<_>>().join(" ");
    if one.chars().count() <= n {
        one
    } else {
        let mut o: String = one.chars().take(n.saturating_sub(1)).collect();
        o.push_str("...");
        o
    }
}

/// The last `n` chars of a string (char-safe).
fn tail_chars(s: &str, n: usize) -> String {
    let total = s.chars().count();
    if total <= n {
        s.to_string()
    } else {
        s.chars().skip(total - n).collect()
    }
}

/// Safe basename for local attachment downloads (no path separators or traversal).
fn safe_name(name: &str) -> String {
    let normalized = name.replace('\\', "/");
    let base = normalized.rsplit('/').next().unwrap_or("file");
    let cleaned: String = base
        .chars()
        .map(|c| if c.is_alphanumeric() || matches!(c, '.' | '_' | '-' | ' ') { c } else { '_' })
        .collect();
    let trimmed = cleaned.trim_matches(|c| c == ' ' || c == '.').to_string();
    if trimmed.is_empty() { "file".into() } else { trimmed.chars().take(120).collect() }
}

/// Best-effort MIME type from a filename extension.
fn mime_for(name: &str) -> String {
    let ext = name.rsplit('.').next().unwrap_or("").to_ascii_lowercase();
    let mime = match ext.as_str() {
        "png" => "image/png",
        "jpg" | "jpeg" => "image/jpeg",
        "gif" => "image/gif",
        "webp" => "image/webp",
        "svg" => "image/svg+xml",
        "pdf" => "application/pdf",
        "txt" => "text/plain",
        "md" => "text/markdown",
        "json" => "application/json",
        "csv" => "text/csv",
        "html" | "htm" => "text/html",
        "zip" => "application/zip",
        "mp3" => "audio/mpeg",
        "mp4" => "video/mp4",
        _ => "application/octet-stream",
    };
    mime.to_string()
}

/// UTC time of day as `HH:MM:SS`.
fn now_hms() -> String {
    let secs = SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_secs()).unwrap_or(0);
    let t = secs % 86400;
    format!("{:02}:{:02}:{:02}", t / 3600, (t % 3600) / 60, t % 60)
}

/// Milliseconds since the process started (monotonic; shared clock for idle logic).
fn now_ms() -> u64 {
    static START: OnceLock<Instant> = OnceLock::new();
    START.get_or_init(Instant::now).elapsed().as_millis() as u64
}

/// Spawn a helper thread with a small stack (they only do I/O; the default stack reserve is
/// pointless for them).
fn spawn_small<F, T>(name: &str, f: F) -> thread::JoinHandle<T>
where
    F: FnOnce() -> T + Send + 'static,
    T: Send + 'static,
{
    thread::Builder::new()
        .name(name.to_string())
        .stack_size(128 * 1024)
        .spawn(f)
        .expect("spawn helper thread")
}

/// Percent-encode a URL path segment (unreserved characters stay as-is).
fn urlencode(s: &str) -> String {
    let mut o = String::new();
    for b in s.bytes() {
        if b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_' | b'.' | b'~') {
            o.push(b as char);
        } else {
            o.push_str(&format!("%{:02X}", b));
        }
    }
    o
}

// =================================================================================================
// Minimal HTTP/1.1 client (plain HTTP over TcpStream; the switchboard sits on LAN/tailnet)
// =================================================================================================
#[derive(Clone, Debug)]
/// A parsed `http://host[:port][/base]` switchboard URL.
struct Url {
    host: String,
    port: u16,
    base: String,
}

impl Url {
    fn display(&self) -> String {
        format!("http://{}:{}{}", self.host, self.port, self.base)
    }
}

/// Parse the switchboard URL; `https://` is rejected (plain HTTP on Tailnet/LAN only).
fn parse_url(s: &str) -> Result<Url, String> {
    let s = s.trim();
    if s.starts_with("https://") {
        return Err("https:// is not supported by the native bridge - use the http:// switchboard URL (tailnet/LAN is already encrypted)".into());
    }
    let rest = s.strip_prefix("http://").ok_or("switchboard URL must start with http://")?;
    let (hostport, base) = match rest.find('/') {
        Some(i) => (&rest[..i], &rest[i..]),
        None => (rest, ""),
    };
    let (host, port) = match hostport.rsplit_once(':') {
        Some((h, p)) => (h.to_string(), p.parse::<u16>().map_err(|_| "bad port in URL")?),
        None => (hostport.to_string(), 80),
    };
    if host.is_empty() {
        return Err("switchboard URL has no host".into());
    }
    Ok(Url { host, port, base: base.trim_end_matches('/').to_string() })
}

/// Decode an HTTP/1.1 chunked transfer-encoded body.
fn dechunk(mut b: &[u8]) -> Result<Vec<u8>, String> {
    let mut out = Vec::new();
    loop {
        let line_end = match b.windows(2).position(|w| w == b"\r\n") {
            Some(p) => p,
            None => return Err("bad chunked body".into()),
        };
        let size_str = std::str::from_utf8(&b[..line_end]).map_err(|_| "bad chunk size")?;
        let size = usize::from_str_radix(size_str.split(';').next().unwrap_or("").trim(), 16)
            .map_err(|_| "bad chunk size")?;
        b = &b[line_end + 2..];
        if size == 0 {
            break;
        }
        if b.len() < size {
            return Err("truncated chunk".into());
        }
        out.extend_from_slice(&b[..size]);
        b = &b[size..];
        if b.starts_with(b"\r\n") {
            b = &b[2..];
        }
    }
    Ok(out)
}

/// Hand-rolled HTTP/1.1 request over `TcpStream` (`Connection: close`); returns `(status, body bytes)`.
///
/// Tries every resolved address, enforces read/write timeouts and decodes chunked or
/// `Content-Length` bodies.
fn http_request_raw(
    url: &Url, method: &str, path: &str, payload: Option<&[u8]>,
    content_type: Option<&str>, timeout: Duration,
) -> Result<(u16, Vec<u8>), String> {
    let addr_str = format!("{}:{}", url.host, url.port);
    let addrs: Vec<_> = addr_str
        .to_socket_addrs()
        .map_err(|e| format!("resolve {}: {}", url.host, e))?
        .collect();
    if addrs.is_empty() {
        return Err(format!("cannot resolve {}", url.host));
    }
    let conn_to = timeout.min(Duration::from_secs(10));
    let mut stream: Option<TcpStream> = None;
    let mut last_err = String::new();
    for a in addrs {
        match TcpStream::connect_timeout(&a, conn_to) {
            Ok(s) => {
                stream = Some(s);
                break;
            }
            Err(e) => last_err = e.to_string(),
        }
    }
    let mut stream = stream.ok_or_else(|| format!("connection refused ({}:{})", url.host, url.port))?;
    let _ = stream.set_read_timeout(Some(timeout));
    let _ = stream.set_write_timeout(Some(Duration::from_secs(10)));
    let mut req = format!(
        "{method} {}{path} HTTP/1.1\r\nHost: {}:{}\r\nAccept: */*\r\nUser-Agent: sphere-bridge-rs/{VERSION}\r\nConnection: close\r\n",
        url.base, url.host, url.port
    );
    let body_bytes = payload.unwrap_or(&[]);
    if let Some(ct) = content_type {
        req.push_str(&format!("Content-Type: {ct}\r\n"));
    }
    if payload.is_some() {
        req.push_str(&format!("Content-Length: {}\r\n", body_bytes.len()));
    }
    req.push_str("\r\n");
    let mut bytes = req.into_bytes();
    bytes.extend_from_slice(body_bytes);
    stream.write_all(&bytes).map_err(|e| format!("write: {e}"))?;
    let mut raw = Vec::new();
    let mut buf = [0u8; 8192];
    loop {
        match stream.read(&mut buf) {
            Ok(0) => break,
            Ok(n) => raw.extend_from_slice(&buf[..n]),
            Err(e) if e.kind() == std::io::ErrorKind::Interrupted => continue,
            Err(e) => {
                let _ = last_err;
                return Err(format!("read: {e}"));
            }
        }
    }
    let split = raw.windows(4).position(|w| w == b"\r\n\r\n").ok_or("bad HTTP response")?;
    let head = String::from_utf8_lossy(&raw[..split]).to_string();
    let mut body = raw[split + 4..].to_vec();
    let status: u16 = head
        .lines()
        .next()
        .and_then(|l| l.split_whitespace().nth(1))
        .and_then(|s| s.parse().ok())
        .ok_or("bad HTTP status line")?;
    let mut chunked = false;
    let mut clen: Option<usize> = None;
    for line in head.lines().skip(1) {
        if let Some((k, v)) = line.split_once(':') {
            let k = k.trim().to_ascii_lowercase();
            let v = v.trim();
            if k == "content-length" {
                clen = v.parse().ok();
            } else if k == "transfer-encoding" && v.to_ascii_lowercase().contains("chunked") {
                chunked = true;
            }
        }
    }
    if chunked {
        body = dechunk(&body)?;
    } else if let Some(n) = clen {
        if body.len() > n {
            body.truncate(n);
        }
    }
    Ok((status, body))
}

/// JSON HTTP helper over `http_request_raw`.
fn http_request(url: &Url, method: &str, path: &str, payload: Option<&str>, timeout: Duration) -> Result<(u16, String), String> {
    let ct = if payload.is_some() { Some("application/json") } else { None };
    let (st, body) = http_request_raw(url, method, path, payload.map(|s| s.as_bytes()), ct, timeout)?;
    Ok((st, String::from_utf8_lossy(&body).to_string()))
}

/// Binary GET helper for attachment downloads.
fn http_get_bytes(url: &Url, path: &str, timeout: Duration) -> Result<(u16, Vec<u8>), String> {
    http_request_raw(url, "GET", path, None, None, timeout)
}

/// Raw-body POST helper for attachment uploads.
fn http_post_bytes(url: &Url, path: &str, data: &[u8], timeout: Duration) -> Result<(u16, Vec<u8>), String> {
    http_request_raw(url, "POST", path, Some(data), Some("application/octet-stream"), timeout)
}

/// Best-effort local hostname (`COMPUTERNAME`, `HOSTNAME` or `/etc/hostname`).
fn hostname() -> String {
    env::var("COMPUTERNAME")
        .or_else(|_| env::var("HOSTNAME"))
        .ok()
        .filter(|s| !s.is_empty())
        .or_else(|| fs::read_to_string("/etc/hostname").ok().map(|s| s.trim().to_string()))
        .unwrap_or_else(|| "unknown".into())
}

// =================================================================================================
// Args / config (same JSON schema as sphere_bridge.py --install writes)
// =================================================================================================
#[derive(Clone, Debug)]
/// Parsed CLI options plus defaults / config file (same JSON schema as `sphere_bridge.py`).
struct Args {
    sphere: String,
    system: String,
    harness: String,
    introduction: Option<String>,
    label: Option<String>,
    tags: String,
    provider: Option<String>,
    models: String,
    cwd: String,
    bin: Option<String>,
    command_json: Option<String>,
    auto_approve: bool,
    extra_args: Option<String>,
    state_dir: String,
    history_chars: usize,
    timeout: f64,
    wait: f64,
    heartbeat: f64,
    verbose: bool,
    config: Option<String>,
    install: bool,
    uninstall: bool,
    dry_run: bool,
}

impl Default for Args {
    fn default() -> Self {
        Args {
            sphere: env::var("SPHERE_URL").unwrap_or_else(|_| DEFAULT_SPHERE.to_string()),
            system: String::new(),
            harness: String::new(),
            introduction: None,
            label: None,
            tags: String::new(),
            provider: None,
            models: String::new(),
            cwd: env::current_dir()
                .map(|p| p.to_string_lossy().to_string())
                .unwrap_or_else(|_| ".".into()),
            bin: None,
            command_json: None,
            auto_approve: false,
            extra_args: None,
            state_dir: home_dir().join(".config").join("sphere-bridge").to_string_lossy().to_string(),
            history_chars: 6000,
            timeout: 900.0,
            wait: 25.0,
            heartbeat: 10.0,
            verbose: false,
            config: None,
            install: false,
            uninstall: false,
            dry_run: false,
        }
    }
}

/// Overlay values from a saved JSON config file onto `Args` (applied before explicit flags).
fn apply_config_file(a: &mut Args, path: &str) -> Result<(), String> {
    let text = fs::read_to_string(expand_home(path)).map_err(|e| format!("cannot read config {}: {e}", path))?;
    let j = parse_json(&text).map_err(|e| format!("config {} is not valid JSON: {e}", path))?;
    let m = match &j {
        J::Obj(m) => m,
        _ => return Err("config must be a JSON object".into()),
    };
    for (k, v) in m {
        match k.as_str() {
            "sphere" => if let Some(s) = v.as_str() { a.sphere = s.to_string() },
            "system" => if let Some(s) = v.as_str() { a.system = s.to_string() },
            "harness" => if let Some(s) = v.as_str() { a.harness = s.to_string() },
            "introduction" => a.introduction = v.as_str().map(|s| s.to_string()),
            "label" => a.label = v.as_str().map(|s| s.to_string()),
            "tags" => if let Some(s) = v.as_str() { a.tags = s.to_string() },
            "provider" => a.provider = v.as_str().map(|s| s.to_string()),
            "models" => if let Some(s) = v.as_str() { a.models = s.to_string() },
            "cwd" => if let Some(s) = v.as_str() { a.cwd = s.to_string() },
            "bin" => a.bin = v.as_str().map(|s| s.to_string()),
            "command_json" => a.command_json = v.as_str().map(|s| s.to_string()),
            "auto_approve" => if let Some(b) = v.as_bool() { a.auto_approve = b },
            "extra_args" => a.extra_args = v.as_str().map(|s| s.to_string()),
            "state_dir" => if let Some(s) = v.as_str() { a.state_dir = s.to_string() },
            "history_chars" => if let Some(n) = v.as_f64() { a.history_chars = n.max(100.0) as usize },
            "timeout" => if let Some(n) = v.as_f64() { a.timeout = n },
            "wait" => if let Some(n) = v.as_f64() { a.wait = n },
            "heartbeat" => if let Some(n) = v.as_f64() { a.heartbeat = n },
            "verbose" => if let Some(b) = v.as_bool() { a.verbose = b },
            _ => {}
        }
    }
    Ok(())
}

/// Value of a `--flag value` or `--flag=value` option.
fn flag_value(raw: &[String], i: &mut usize, inline: &Option<String>, name: &str) -> Result<String, String> {
    if let Some(v) = inline {
        return Ok(v.clone());
    }
    *i += 1;
    raw.get(*i).cloned().ok_or_else(|| format!("{} needs a value", name))
}

/// Parse argv in two passes: locate + apply `--config` as defaults, then apply explicit flags on top.
fn parse_args(raw: &[String]) -> Result<Args, String> {
    let mut a = Args::default();
    // pass 1: locate --config and apply it as defaults
    let mut i = 0;
    let mut config_path: Option<String> = None;
    while i < raw.len() {
        let arg = &raw[i];
        if arg == "--config" && i + 1 < raw.len() {
            config_path = Some(raw[i + 1].clone());
            i += 2;
            continue;
        }
        if let Some(v) = arg.strip_prefix("--config=") {
            config_path = Some(v.to_string());
        }
        i += 1;
    }
    if let Some(p) = &config_path {
        a.config = Some(p.clone());
        apply_config_file(&mut a, p)?;
    }
    // pass 2: explicit flags override
    let mut i = 0;
    while i < raw.len() {
        let arg = raw[i].clone();
        let (name, inline): (String, Option<String>) = match arg.split_once('=') {
            Some((n, v)) if n.starts_with("--") => (n.to_string(), Some(v.to_string())),
            _ => (arg.clone(), None),
        };
        match name.as_str() {
            "--sphere" => a.sphere = flag_value(raw, &mut i, &inline, &name)?,
            "--system" => a.system = flag_value(raw, &mut i, &inline, &name)?,
            "--harness" => a.harness = flag_value(raw, &mut i, &inline, &name)?,
            "--introduction" | "--intro" => a.introduction = Some(flag_value(raw, &mut i, &inline, &name)?),
            "--label" => a.label = Some(flag_value(raw, &mut i, &inline, &name)?),
            "--tags" => a.tags = flag_value(raw, &mut i, &inline, &name)?,
            "--provider" => a.provider = Some(flag_value(raw, &mut i, &inline, &name)?),
            "--models" => a.models = flag_value(raw, &mut i, &inline, &name)?,
            "--cwd" => a.cwd = flag_value(raw, &mut i, &inline, &name)?,
            "--bin" => a.bin = Some(flag_value(raw, &mut i, &inline, &name)?),
            "--command-json" => a.command_json = Some(flag_value(raw, &mut i, &inline, &name)?),
            "--extra-args" => a.extra_args = Some(flag_value(raw, &mut i, &inline, &name)?),
            "--state-dir" => a.state_dir = flag_value(raw, &mut i, &inline, &name)?,
            "--history-chars" => a.history_chars = flag_value(raw, &mut i, &inline, &name)?.parse().map_err(|_| "--history-chars must be a number")?,
            "--timeout" => a.timeout = flag_value(raw, &mut i, &inline, &name)?.parse().map_err(|_| "--timeout must be a number")?,
            "--wait" => a.wait = flag_value(raw, &mut i, &inline, &name)?.parse().map_err(|_| "--wait must be a number")?,
            "--heartbeat" => a.heartbeat = flag_value(raw, &mut i, &inline, &name)?.parse().map_err(|_| "--heartbeat must be a number")?,
            "--auto-approve" => a.auto_approve = true,
            "--verbose" => a.verbose = true,
            "--install" => a.install = true,
            "--uninstall" => a.uninstall = true,
            "--dry-run" => a.dry_run = true,
            "--config" => {
                // already applied in pass 1; consume the value to keep the cursor aligned
                if inline.is_none() {
                    i += 1;
                }
            }
            other => return Err(format!("unknown option {}", other)),
        }
        i += 1;
    }
    Ok(a)
}

/// The `--help` usage text.
fn help_text() -> String {
    format!(
        "sphere-bridge {VERSION} (native rust, zero dependencies) - connect a CLI harness to Mother Sphere\n\
\n\
usage:\n\
  sphere-bridge --system ID --harness codex|antigravity|custom [options]\n\
  sphere-bridge --install --system ID --harness ... [options]     install as a per-user service + verify online\n\
  sphere-bridge --uninstall --system ID [--config FILE]          stop, remove the service, unregister\n\
  sphere-bridge --config FILE                                     run using a saved config (flags override it)\n\
\n\
options:\n\
  --sphere URL          switchboard base URL (default {DEFAULT_SPHERE}, env SPHERE_URL)\n\
  --introduction TEXT   your card in every agent's list_agents (alias --intro)\n\
  --label NAME / --tags a,b\n\
  --cwd DIR             workspace the harness runs in\n\
  --bin PATH            harness binary (default: codex / agy from PATH)\n\
  --models a,b          model labels exposed as <provider>/<label> in the picker\n\
  --auto-approve        codex: --sandbox workspace-write; antigravity: --dangerously-skip-permissions\n\
  --command-json JSON   custom harness argv template, placeholders {{prompt}} {{model}} (stdin if no {{prompt}})\n\
  --extra-args JSON     extra argv appended to the harness command\n\
  --state-dir DIR       default ~/.config/sphere-bridge\n\
  --history-chars N     transcript budget replayed on fresh prompts (default 6000)\n\
  --timeout SEC         per-message harness timeout (default 900)\n\
  --wait SEC            inbox long-poll (default 25)   --heartbeat SEC (default 10)\n\
  --verbose / --version\n\
\n\
same protocol and config schema as bridge/sphere_bridge.py; {TTL_NOTE}\n"
    )
}

// =================================================================================================
// State (compatible with sphere_bridge.py's <state_dir>/<system>.json)
// =================================================================================================
#[derive(Clone, Debug, Default)]
/// One transcript entry (`role`: "user" or "assistant", plus its text).
struct Turn {
    role: String,
    text: String,
}

#[derive(Clone, Debug, Default)]
/// Per-session bridge state: the harness-native conversation id (e.g. Codex thread id) and the bounded transcript.
struct Session {
    native: Option<String>,
    turns: Vec<Turn>,
}

#[derive(Clone, Debug, Default)]
/// The state file content: sessions keyed by bridge session id (`brs_...`).
struct State {
    sessions: BTreeMap<String, Session>,
}

/// Load the state file; an absent or unreadable file yields an empty `State`.
fn load_state(path: &Path) -> State {
    let mut st = State::default();
    let text = match fs::read_to_string(path) {
        Ok(t) => t,
        Err(_) => return st,
    };
    let j = match parse_json(&text) {
        Ok(j) => j,
        Err(_) => return st,
    };
    if let Some(J::Obj(sessions)) = j.get("sessions") {
        for (sid, sv) in sessions {
            let mut sess = Session::default();
            if let Some(n) = sv.get("native").and_then(|v| v.as_str()) {
                sess.native = Some(n.to_string());
            }
            if let Some(turns) = sv.get("turns").and_then(|v| v.as_arr()) {
                for t in turns {
                    sess.turns.push(Turn {
                        role: t.get("role").and_then(|v| v.as_str()).unwrap_or("user").to_string(),
                        text: t.get("text").and_then(|v| v.as_str()).unwrap_or("").to_string(),
                    });
                }
            }
            st.sessions.insert(sid.clone(), sess);
        }
    }
    st
}

/// Write the state file atomically (temp file + rename); best effort.
fn save_state(path: &Path, state: &State) {
    let mut sess_pairs: Vec<(String, J)> = Vec::new();
    for (sid, sess) in &state.sessions {
        let turns: Vec<J> = sess
            .turns
            .iter()
            .map(|t| J::Obj(vec![("role".into(), J::Str(t.role.clone())), ("text".into(), J::Str(t.text.clone()))]))
            .collect();
        let native = match &sess.native {
            Some(n) => J::Str(n.clone()),
            None => J::Null,
        };
        sess_pairs.push((
            sid.clone(),
            J::Obj(vec![("native".into(), native), ("turns".into(), J::Arr(turns))]),
        ));
    }
    let root = J::Obj(vec![("sessions".into(), J::Obj(sess_pairs))]);
    let tmp = path.with_extension("tmp");
    if fs::write(&tmp, to_json(&root)).is_ok() {
        let _ = fs::rename(&tmp, path);
    }
}

// =================================================================================================
// Harness output
// =================================================================================================
#[derive(Clone, Debug, Default)]
/// Token / cost usage reported by a harness turn.
struct Usage {
    input: i64,
    output: i64,
    reasoning: i64,
    cache_read: i64,
    cache_write: i64,
    cost: f64,
}

#[derive(Clone, Debug, Default)]
/// Normalized harness output for one turn: reply text, optional usage, native conversation id and error.
struct Parsed {
    text: String,
    usage: Option<Usage>,
    native: Option<String>,
    error: Option<String>,
}

#[derive(Clone, Debug)]
/// The outcome posted back to the switchboard for one message (`kind` = "reply" | "error").
struct ReplyOut {
    kind: String,
    text: String,
    usage: Option<Usage>,
    model: Option<String>,
}

/// Integer from an optional JSON number (0 when missing or non-numeric).
fn jint(v: Option<&J>) -> i64 {
    v.and_then(|x| x.as_f64()).map(|n| n as i64).unwrap_or(0)
}

/// Parse `codex exec --json` JSONL stdout: `thread.started` (native id), `item.completed`
/// agent messages, `turn.completed` usage and `turn.failed` / `error` messages.
fn parse_codex(stdout: &str) -> Parsed {
    let mut texts: Vec<String> = Vec::new();
    let mut usage: Option<Usage> = None;
    let mut native: Option<String> = None;
    let mut error: Option<String> = None;
    let mut saw_event = false;
    for line in stdout.lines() {
        let s = line.trim();
        if !s.starts_with('{') {
            continue;
        }
        let ev = match parse_json(s) {
            Ok(v) => v,
            Err(_) => continue,
        };
        saw_event = true;
        match ev.get("type").and_then(|v| v.as_str()) {
            Some("thread.started") => {
                if let Some(t) = ev.get("thread_id").and_then(|v| v.as_str()) {
                    native = Some(t.to_string());
                }
            }
            Some("item.completed") => {
                if let Some(item) = ev.get("item") {
                    if item.get("type").and_then(|v| v.as_str()) == Some("agent_message") {
                        if let Some(tx) = item.get("text").and_then(|v| v.as_str()) {
                            if !tx.is_empty() {
                                texts.push(tx.to_string());
                            }
                        }
                    }
                }
            }
            Some("turn.completed") => {
                if let Some(u) = ev.get("usage") {
                    usage = Some(Usage {
                        input: jint(u.get("input_tokens")),
                        output: jint(u.get("output_tokens")),
                        reasoning: jint(u.get("reasoning_output_tokens")),
                        cache_read: jint(u.get("cached_input_tokens")),
                        cache_write: 0,
                        cost: 0.0,
                    });
                }
            }
            Some("turn.failed") | Some("error") => {
                let e = ev.get("error").or_else(|| ev.get("message"));
                let msg = match e {
                    Some(J::Str(s)) => s.clone(),
                    Some(J::Obj(m)) => m
                        .iter()
                        .find(|(k, _)| k == "message" || k == "detail")
                        .and_then(|(_, v)| v.as_str())
                        .map(|s| s.to_string())
                        .unwrap_or_else(|| to_json(&J::Obj(m.clone()))),
                    Some(other) => to_json(other),
                    None => "turn failed".into(),
                };
                error = Some(msg);
            }
            _ => {}
        }
    }
    if !saw_event {
        return Parsed { text: stdout.trim().to_string(), usage: None, native: None, error: None };
    }
    let text = texts
        .iter()
        .map(|t| t.trim())
        .filter(|t| !t.is_empty())
        .collect::<Vec<_>>()
        .join("\n\n");
    Parsed { text, usage, native, error }
}

// =================================================================================================
// Bridge
// =================================================================================================
/// One bridge line: configuration, state, HTTP helpers, harness invocation, transcript memory and the inbox loop.
struct Bridge {
    a: Args,
    url: Url,
    harness: String,
    system: String,
    cwd: String,
    state_dir: PathBuf,
    state_path: PathBuf,
    state: State,
    introduction: String,
    tags: Vec<String>,
    models: Vec<(String, String)>,
    extra_argv: Vec<String>,
    command_argv: Vec<String>,
    version: String,
    registered: Arc<AtomicBool>,
}

/// Result of a registration attempt: `Ok` = registered, `Retry` = transient failure, `Fatal` = rejected (exit code 2).
enum Reg {
    Ok,
    Retry,
    Fatal,
}

impl Bridge {
    /// Validate the options, resolve the workspace + state dir, load transcript state and detect the harness version.
    fn new(a: Args) -> Result<Bridge, String> {
        let harness = a.harness.trim().to_ascii_lowercase();
        if !matches!(harness.as_str(), "codex" | "antigravity" | "custom") {
            return Err(format!("unknown harness '{}' (choose codex | antigravity | custom)", a.harness));
        }
        let sphere = a.sphere.trim().trim_end_matches('/').to_string();
        let url = parse_url(&sphere)?;
        let system = a.system.trim().to_ascii_lowercase();
        if system.is_empty() {
            return Err("system id must not be empty".into());
        }
        let cwd = abs_path(&a.cwd)?;
        if !Path::new(&cwd).is_dir() {
            return Err(format!("--cwd is not a directory: {}", cwd));
        }
        let state_dir = expand_home(&a.state_dir);
        if !state_dir.is_absolute() {
            return Err("--state-dir must be an absolute path".into());
        }
        fs::create_dir_all(&state_dir).map_err(|e| format!("cannot create state dir {}: {e}", state_dir.display()))?;
        let provider = a
            .provider
            .clone()
            .map(|p| p.trim().to_ascii_lowercase())
            .filter(|p| !p.is_empty())
            .unwrap_or_else(|| harness.clone());
        let introduction = a
            .introduction
            .clone()
            .map(|s| s.trim().to_string())
            .filter(|s| !s.is_empty())
            .unwrap_or_else(|| format!("agent on {} - a {} CLI bridge line on this machine.", system, harness));
        let tags: Vec<String> = a.tags.split(',').map(|t| t.trim().to_string()).filter(|t| !t.is_empty()).take(16).collect();
        let models: Vec<(String, String)> = a
            .models
            .split(',')
            .map(|m| m.trim())
            .filter(|m| !m.is_empty())
            .map(|m| (provider.clone(), m.to_string()))
            .collect();
        let extra_argv = match &a.extra_args {
            Some(s) if !s.trim().is_empty() => json_str_list(s, "--extra-args")?,
            _ => Vec::new(),
        };
        let command_argv = match &a.command_json {
            Some(s) if !s.trim().is_empty() => json_str_list(s, "--command-json")?,
            _ => Vec::new(),
        };
        if harness == "custom" && command_argv.is_empty() {
            return Err("custom harness requires --command-json '[\"prog\", \"{prompt}\"]'".into());
        }
        let state_path = state_dir.join(format!("{}.json", system));
        let state = load_state(&state_path);
        let mut b = Bridge {
            url,
            harness,
            system,
            cwd,
            state_dir,
            state_path,
            state,
            introduction,
            tags,
            models,
            extra_argv,
            command_argv,
            version: String::new(),
            registered: Arc::new(AtomicBool::new(false)),
            a,
        };
        b.version = b.detect_version();
        Ok(b)
    }

    /// Log one timestamped line prefixed with the line id to stderr.
    fn log(&self, msg: &str) {
        eprintln!("[{}] [sphere-bridge:{}] {}", now_hms(), self.system, msg);
    }
    /// Log only when `--verbose` is set.
    fn vlog(&self, msg: &str) {
        if self.a.verbose {
            self.log(msg);
        }
    }

    // -- file attachments --------------------------------------------------------
    /// Download message attachments into `<state_dir>/files/<message_id>/` and return local paths.
    fn download_files(&self, message_id: &str, files: &[J]) -> Vec<String> {
        let dir = self.state_dir.join("files").join(safe_name(message_id));
        let mut paths = Vec::new();
        for f in files {
            let fid = match f.get("id").and_then(|v| v.as_str()) {
                Some(v) if !v.is_empty() => v,
                _ => continue,
            };
            let name = safe_name(f.get("name").and_then(|v| v.as_str()).unwrap_or(fid));
            let api = format!("/api/files/{}", urlencode(fid));
            match http_get_bytes(&self.url, &api, Duration::from_secs(60)) {
                Ok((200, data)) => {
                    if let Err(e) = fs::create_dir_all(&dir) {
                        self.log(&format!("could not create attachment dir: {e}"));
                        continue;
                    }
                    let mut target = dir.join(&name);
                    if target.exists() {
                        let n = fs::read_dir(&dir).map(|it| it.count()).unwrap_or(0);
                        target = dir.join(format!("{}-{}", n, name));
                    }
                    if let Err(e) = fs::write(&target, &data) {
                        self.log(&format!("could not save attachment {}: {e}", target.display()));
                        continue;
                    }
                    self.vlog(&format!("attachment {} -> {} ({} bytes)", name, target.display(), data.len()));
                    paths.push(target.to_string_lossy().to_string());
                }
                Ok((st, _)) => self.log(&format!("could not download attachment {} (HTTP {})", name, st)),
                Err(e) => self.log(&format!("could not download attachment {}: {}", name, e)),
            }
        }
        paths
    }

    /// Append downloaded local attachment paths to the prompt text.
    fn with_attachments(&self, message_id: &str, text: &str, files: &[J]) -> String {
        let paths = self.download_files(message_id, files);
        if paths.is_empty() {
            return text.to_string();
        }
        let block = format!(
            "Attached files (saved locally):\n{}",
            paths.iter().map(|p| format!("- {}", p)).collect::<Vec<_>>().join("\n")
        );
        if text.is_empty() { block } else { format!("{}\n\n{}", text, block) }
    }

    /// Upload one local file to the switchboard; returns its file id or None.
    fn upload_file(&self, path: &str) -> Option<String> {
        let p = expand_home(path.trim());
        let data = match fs::read(&p) {
            Ok(d) => d,
            Err(e) => {
                self.log(&format!("could not read attachment {}: {}", path, e));
                return None;
            }
        };
        let name = safe_name(p.file_name().and_then(|s| s.to_str()).unwrap_or("file"));
        let mime = mime_for(&name);
        let api = format!("/api/files?name={}&mime={}", urlencode(&name), urlencode(&mime));
        match http_post_bytes(&self.url, &api, &data, Duration::from_secs(60)) {
            Ok((200, body)) => {
                let s = String::from_utf8_lossy(&body);
                match parse_json(&s) {
                    Ok(v) => {
                        let fid = v.get("file").and_then(|f| f.get("id")).and_then(|i| i.as_str()).map(|s| s.to_string());
                        if let Some(id) = &fid {
                            self.vlog(&format!("attached {} -> {}", name, id));
                        } else {
                            self.log(&format!("upload rejected for {}: {}", path, short(&s, 160)));
                        }
                        fid
                    }
                    Err(e) => {
                        self.log(&format!("upload response parse error: {}", e));
                        None
                    }
                }
            }
            Ok((st, body)) => {
                self.log(&format!(
                    "upload rejected for {} (HTTP {}): {}",
                    path, st, short(&String::from_utf8_lossy(&body), 160)
                ));
                None
            }
            Err(e) => {
                self.log(&format!("could not upload attachment {}: {}", path, e));
                None
            }
        }
    }

    /// Strip `[[attach: /path]]` markers from a reply and upload each referenced file.
    fn extract_attachments(&self, text: &str) -> (String, Vec<String>) {
        let mut out = String::new();
        let mut rest = text;
        let mut ids = Vec::new();
        while let Some(start) = rest.find("[[attach:") {
            out.push_str(&rest[..start]);
            let after = &rest[start + "[[attach:".len()..];
            if let Some(end) = after.find("]]") {
                let path = after[..end].trim();
                if let Some(fid) = self.upload_file(path) {
                    ids.push(fid);
                }
                rest = &after[end + 2..];
            } else {
                out.push_str(&rest[start..]);
                rest = "";
                break;
            }
        }
        out.push_str(rest);
        if out != text {
            let mut cleaned = String::new();
            let mut blank = 0;
            for line in out.lines() {
                let trimmed_end = line.trim_end();
                if trimmed_end.is_empty() {
                    blank += 1;
                } else {
                    blank = 0;
                }
                if blank <= 2 {
                    cleaned.push_str(trimmed_end);
                    cleaned.push('\n');
                }
            }
            out = cleaned.trim().to_string();
        }
        (out, ids)
    }

    // -- executable resolution --------------------------------------------------------------
    /// The harness executable for the preset (`--bin` overrides codex/agy; custom uses argv[0]).
    fn exe_for_profile(&self) -> String {
        if self.harness == "custom" {
            return self.command_argv.first().cloned().unwrap_or_default();
        }
        self.a.bin.clone().filter(|b| !b.trim().is_empty()).unwrap_or_else(|| {
            match self.harness.as_str() {
                "antigravity" => "agy".to_string(),
                _ => "codex".to_string(),
            }
        })
    }

    /// Resolve the executable on PATH; on Windows `.cmd`/`.bat` shims are wrapped in `cmd.exe /d /s /c`
    /// and flagged as shims.
    fn resolve_exe(&self) -> Result<(Vec<String>, bool), String> {
        let exe = self.exe_for_profile();
        if exe.is_empty() {
            return Err("no harness binary configured".into());
        }
        let pb = Path::new(&exe);
        let found: PathBuf = if exe.contains('/') || exe.contains('\\') || pb.is_absolute() {
            if pb.exists() {
                pb.to_path_buf()
            } else {
                return Err(format!("'{}' does not exist - check --bin", exe));
            }
        } else {
            find_on_path(&exe).ok_or_else(|| {
                format!("'{}' was not found on PATH - install the {} CLI or pass --bin", exe, self.harness)
            })?
        };
        #[cfg(windows)]
        {
            let low = found.to_string_lossy().to_lowercase();
            if low.ends_with(".cmd") || low.ends_with(".bat") {
                let comspec = env::var("COMSPEC").unwrap_or_else(|_| "cmd.exe".to_string());
                return Ok((
                    vec![comspec, "/d".into(), "/s".into(), "/c".into(), found.to_string_lossy().to_string()],
                    true,
                ));
            }
        }
        Ok((vec![found.to_string_lossy().to_string()], false))
    }

    /// Run `<harness> --version` and keep the first line (best effort; empty for custom).
    fn detect_version(&self) -> String {
        if self.harness == "custom" {
            return String::new();
        }
        let (mut argv, _) = match self.resolve_exe() {
            Ok(v) => v,
            Err(_) => return String::new(),
        };
        argv.push("--version".into());
        let mut cmd = Command::new(&argv[0]);
        cmd.args(&argv[1..]);
        cmd.stdin(Stdio::null()).stdout(Stdio::piped()).stderr(Stdio::null());
        let out = match cmd.output() {
            Ok(o) => o,
            Err(_) => return String::new(),
        };
        let text = String::from_utf8_lossy(&out.stdout);
        text.lines().next().map(|l| l.trim().chars().take(80).collect::<String>()).unwrap_or_default()
    }

    /// Whether native Codex thread resume is safe here (never for Windows .cmd/.bat shims).
    fn native_allowed(&self) -> bool {
        if self.harness != "codex" {
            return false;
        }
        if cfg!(windows) {
            return match self.resolve_exe() {
                Ok((_, is_cmd)) => !is_cmd,
                Err(_) => false,
            };
        }
        true
    }

    // -- registration --------------------------------------------------------------------------
    /// Build the POST /register body: card, harness profile, version, cwd, hostname and model catalog.
    fn register_payload(&self) -> J {
        let models: Vec<J> = self
            .models
            .iter()
            .map(|(prov, id)| {
                J::Obj(vec![
                    ("provider".into(), J::Str(prov.clone())),
                    ("id".into(), J::Str(id.clone())),
                    ("name".into(), J::Str(id.clone())),
                    ("variants".into(), J::Arr(Vec::new())),
                ])
            })
            .collect();
        J::Obj(vec![
            ("introduction".into(), J::Str(self.introduction.clone())),
            ("label".into(), J::Str(self.a.label.clone().unwrap_or_else(|| self.system.clone()))),
            ("tags".into(), J::Arr(self.tags.iter().map(|t| J::Str(t.clone())).collect())),
            ("harness".into(), J::Str(self.harness.clone())),
            ("version".into(), J::Str(self.version.clone())),
            ("cwd".into(), J::Str(self.cwd.clone())),
            ("hostname".into(), J::Str(hostname())),
            ("models".into(), J::Arr(models)),
        ])
    }

    /// POST /api/bridge/<id>/register; classifies the result as Ok / Retry / Fatal (e.g. system_exists).
    fn register(&mut self) -> Reg {
        let payload = to_json(&self.register_payload());
        let path = format!("/api/bridge/{}/register", self.system);
        match http_request(&self.url, "POST", &path, Some(&payload), Duration::from_secs(20)) {
            Err(e) => {
                self.log(&format!("switchboard unreachable ({}) - retrying in 5s", short(&e, 120)));
                Reg::Retry
            }
            Ok((200, body)) => {
                let ok = parse_json(&body).ok().and_then(|j| j.get("ok").and_then(|v| v.as_bool())).unwrap_or(false);
                if ok {
                    if !self.registered.swap(true, Ordering::SeqCst) {
                        self.log(&format!("registered on {} as '{}' ({})", self.a.sphere, self.system, self.harness));
                        self.vlog(&format!("cwd={} models={} exe={}", self.cwd, self.models.len(), self.exe_for_profile()));
                    }
                    Reg::Ok
                } else {
                    Reg::Retry
                }
            }
            Ok((status, body)) => {
                let j = parse_json(&body).unwrap_or(J::Null);
                let err = j.get("error").and_then(|v| v.as_str()).unwrap_or("http_error").to_string();
                let detail = j.get("detail").and_then(|v| v.as_str()).unwrap_or("").to_string();
                if matches!(err.as_str(), "bad_system_id" | "bad_introduction" | "system_exists") {
                    self.log(&format!("registration rejected: {}: {}", err, detail));
                    Reg::Fatal
                } else {
                    self.log(&format!("registration failed ({}): {}", if err == "http_error" { format!("HTTP {}", status) } else { err }, detail));
                    Reg::Retry
                }
            }
        }
    }

    // -- transcript memory ---------------------------------------------------------------------
    /// Prefix the most recent transcript turns that fit `history_chars` to a fresh prompt.
    fn with_transcript(sess: &Session, text: &str, history_chars: usize) -> String {
        if sess.turns.is_empty() {
            return text.to_string();
        }
        let budget = history_chars.max(500);
        let mut picked: Vec<String> = Vec::new();
        let mut used = 0usize;
        for t in sess.turns.iter().rev() {
            let label = if t.role == "assistant" { "you" } else { "peer" };
            let chunk = format!("{}: {}", label, t.text);
            if used + chunk.chars().count() > budget {
                if picked.is_empty() {
                    picked.push(chunk.chars().take(budget).collect());
                }
                break;
            }
            used += chunk.chars().count() + 2;
            picked.push(chunk);
        }
        picked.reverse();
        format!(
            "Earlier turns in this mother-sphere thread (peer = the other agent, you = replies from this machine):\n\n{}\n\n---\n\n{}",
            picked.join("\n\n"),
            text
        )
    }

    /// Append a user/assistant turn pair and trim the transcript (max 40 turns / ~2x char budget).
    fn remember(sess: &mut Session, text: &str, reply: &str, history_chars: usize) {
        sess.turns.push(Turn { role: "user".into(), text: text.to_string() });
        sess.turns.push(Turn { role: "assistant".into(), text: reply.to_string() });
        let cap = (history_chars * 2).max(2000);
        loop {
            let total: usize = sess.turns.iter().map(|t| t.text.chars().count()).sum();
            if sess.turns.len() > 2 && (sess.turns.len() > 40 || total > cap) {
                sess.turns.drain(..2);
            } else {
                break;
            }
        }
    }

    // -- harness invocation ---------------------------------------------------------------------
    /// Build `(argv_tail, stdin_text)` for one turn per the harness preset (codex fresh/resume,
    /// antigravity `-p`, custom template).
    fn build_invocation(&self, prompt: &str, model: Option<&str>, native: Option<&str>) -> (Vec<String>, Option<String>) {
        let extra = &self.extra_argv;
        let auto = self.a.auto_approve;
        match self.harness.as_str() {
            "codex" => {
                if let Some(nat) = native {
                    let mut t: Vec<String> = vec!["exec".into(), "resume".into(), "--json".into(), "--skip-git-repo-check".into()];
                    if auto {
                        t.push("--sandbox".into());
                        t.push("workspace-write".into());
                    }
                    t.extend(extra.iter().cloned());
                    if let Some(m) = model {
                        t.push("--model".into());
                        t.push(m.to_string());
                    }
                    t.push(nat.to_string());
                    t.push(prompt.to_string());
                    (t, None)
                } else {
                    let mut t: Vec<String> = vec!["exec".into(), "--json".into(), "--skip-git-repo-check".into()];
                    if auto {
                        t.push("--sandbox".into());
                        t.push("workspace-write".into());
                    }
                    t.extend(extra.iter().cloned());
                    if let Some(m) = model {
                        t.push("--model".into());
                        t.push(m.to_string());
                    }
                    t.push("-".into());
                    (t, Some(prompt.to_string()))
                }
            }
            "antigravity" => {
                let mut t: Vec<String> = vec!["-p".into(), prompt.to_string(), "--output-format".into(), "text".into()];
                if auto {
                    t.push("--dangerously-skip-permissions".into());
                }
                t.extend(extra.iter().cloned());
                if let Some(m) = model {
                    t.push("--model".into());
                    t.push(m.to_string());
                }
                (t, None)
            }
            _ => {
                let has_prompt_ph = self.command_argv.iter().any(|p| p.contains("{prompt}"));
                let t: Vec<String> = self
                    .command_argv
                    .iter()
                    .skip(1)
                    .map(|p| p.replace("{prompt}", prompt).replace("{model}", model.unwrap_or("")))
                    .collect();
                (t, if has_prompt_ph { None } else { Some(prompt.to_string()) })
            }
        }
    }

    /// Run the harness with a timeout (killing it on expiry), piping stdin/stdout/stderr via helper
    /// threads; returns the parsed output.
    fn invoke(&self, prompt: &str, model: Option<&str>, native: Option<&str>) -> Result<Parsed, String> {
        let (tail, stdin_text) = self.build_invocation(prompt, model, native);
        let (prefix, _is_cmd) = self.resolve_exe()?;
        let mut argv: Vec<String> = prefix;
        argv.extend(tail);
        if native.is_some() && cfg!(windows) {
            let len: usize = argv.iter().map(|a| a.len() + 1).sum();
            if len > 30000 {
                return Err("prompt too long for a Windows command line with resume".into());
            }
        }
        self.vlog(&format!("run: {}", short(&argv.iter().take(8).cloned().collect::<Vec<_>>().join(" "), 160)));
        let mut cmd = Command::new(&argv[0]);
        cmd.args(&argv[1..]);
        cmd.current_dir(&self.cwd);
        cmd.env("SPHERE_BRIDGE", "1")
            .env("SPHERE_SYSTEM", &self.system)
            .env("SPHERE_URL", self.url.display());
        cmd.stdin(if stdin_text.is_some() { Stdio::piped() } else { Stdio::null() })
            .stdout(Stdio::piped())
            .stderr(Stdio::piped());
        let mut child = cmd.spawn().map_err(|e| format!("could not start the harness ({}): {e}", argv[0]))?;
        let stdin_handle = child.stdin.take();
        let h_in = spawn_small("stdin", move || {
            if let (Some(mut si), Some(t)) = (stdin_handle, stdin_text) {
                let _ = si.write_all(t.as_bytes());
            }
        });
        let mut so = child.stdout.take().ok_or("no stdout")?;
        let mut se = child.stderr.take().ok_or("no stderr")?;
        let h_out = spawn_small("stdout", move || {
            let mut v = Vec::new();
            let _ = so.read_to_end(&mut v);
            v
        });
        let h_err = spawn_small("stderr", move || {
            let mut v = Vec::new();
            let _ = se.read_to_end(&mut v);
            v
        });
        let deadline = Instant::now() + Duration::from_secs_f64(self.a.timeout.max(1.0));
        let status = loop {
            match child.try_wait() {
                Ok(Some(st)) => break st,
                Ok(None) => {
                    if Instant::now() >= deadline {
                        let _ = child.kill();
                        let _ = child.wait();
                        let _ = h_in.join();
                        return Err(format!("harness timed out after {:.0}s", self.a.timeout));
                    }
                    thread::sleep(Duration::from_millis(20));
                }
                Err(e) => return Err(format!("wait failed: {e}")),
            }
        };
        let _ = h_in.join();
        let out = String::from_utf8_lossy(&h_out.join().unwrap_or_default()).to_string();
        let err = String::from_utf8_lossy(&h_err.join().unwrap_or_default()).to_string();
        if !status.success() {
            let detail = if !err.trim().is_empty() { err.trim().to_string() } else { out.trim().to_string() };
            let tail = if detail.is_empty() { "no output".to_string() } else { tail_chars(&detail, 700) };
            return Err(format!("exit code {}: {}", status.code().map(|c| c.to_string()).unwrap_or_else(|| "?".into()), tail));
        }
        let p = if self.harness == "codex" {
            parse_codex(&out)
        } else {
            Parsed { text: out.trim().to_string(), usage: None, native: None, error: None }
        };
        if let Some(e) = &p.error {
            if p.text.is_empty() {
                return Err(e.clone());
            }
        }
        Ok(p)
    }

    /// Store the updated session state (native id + transcript), save the state file and build the reply outcome.
    fn finish(&mut self, session_id: &str, mut sess: Session, text: &str, p: Parsed, line_model: Option<&str>) -> ReplyOut {
        if let Some(n) = &p.native {
            sess.native = Some(n.clone());
        }
        Self::remember(&mut sess, text, &p.text, self.a.history_chars);
        self.state.sessions.insert(session_id.to_string(), sess);
        save_state(&self.state_path, &self.state);
        ReplyOut {
            kind: "reply".into(),
            text: p.text,
            usage: p.usage,
            model: line_model.map(|s| s.to_string()),
        }
    }

    /// Run one harness turn: native resume when possible, falling back to a fresh run with the replayed transcript.
    fn run_harness(&mut self, session_id: &str, text: &str, line_model: Option<&str>) -> Result<ReplyOut, String> {
        let model = line_model.and_then(model_label);
        let sess = self.state.sessions.get(session_id).cloned().unwrap_or_default();
        if sess.native.is_some() && self.native_allowed() {
            let nat = sess.native.clone().unwrap_or_default();
            match self.invoke(text, model.as_deref(), Some(&nat)) {
                Ok(p) => return Ok(self.finish(session_id, sess, text, p, line_model)),
                Err(e) => {
                    self.log(&format!("native resume failed ({}) - retrying fresh with transcript", short(&e, 160)));
                    let mut sess2 = sess;
                    sess2.native = None;
                    self.state.sessions.insert(session_id.to_string(), sess2);
                    save_state(&self.state_path, &self.state);
                }
            }
        }
        let sess = self.state.sessions.get(session_id).cloned().unwrap_or_default();
        let prompt = Self::with_transcript(&sess, text, self.a.history_chars);
        let p = self.invoke(&prompt, model.as_deref(), None)?;
        Ok(self.finish(session_id, sess, text, p, line_model))
    }

    /// POST the turn outcome (retries on 5xx / transport errors; re-registers on 404).
    fn post_outcome(&mut self, session_id: &str, outcome: &J) -> bool {
        let path = format!("/api/bridge/{}/sessions/{}/turns", self.system, urlencode(session_id));
        let body = to_json(outcome);
        for attempt in 0..4 {
            match http_request(&self.url, "POST", &path, Some(&body), Duration::from_secs(15)) {
                Ok((200, _)) => return true,
                Ok((404, _)) => {
                    let _ = self.register();
                    continue;
                }
                Ok((st, b)) if st >= 500 => {
                    self.log(&format!("turn post failed ({}) - retrying", short(&b, 100)));
                    thread::sleep(Duration::from_secs(1 + attempt));
                }
                Ok((st, b)) => {
                    self.log(&format!("switchboard rejected the turn ({}): {}", st, short(&b, 200)));
                    return false;
                }
                Err(_) => {
                    thread::sleep(Duration::from_secs(1 + attempt));
                }
            }
        }
        self.log("could not deliver the turn outcome - giving up on this message");
        false
    }

    /// Process one inbox work item: run the harness and post the outcome for its message_id.
    fn handle_item(&mut self, item: &J, line_model: Option<&str>) {
        let session_id = item.get("session_id").and_then(|v| v.as_str()).unwrap_or("default").to_string();
        let message_id = item.get("message_id").and_then(|v| v.as_str()).unwrap_or("").to_string();
        let mut text = item.get("text").and_then(|v| v.as_str()).unwrap_or("").to_string();
        if let Some(files) = item.get("files").and_then(|v| v.as_arr()) {
            if !files.is_empty() {
                text = self.with_attachments(&message_id, &text, files);
            }
        }
        let sender = item
            .get("metadata")
            .and_then(|m| m.get("mother_sphere"))
            .and_then(|e| e.get("from"))
            .and_then(|v| v.as_str())
            .unwrap_or("?")
            .to_string();
        self.log(&format!("<- {}: {}", sender, short(&text, 90)));
        let t0 = Instant::now();
        let mut out = match self.run_harness(&session_id, &text, line_model) {
            Ok(o) => o,
            Err(e) => ReplyOut { kind: "error".into(), text: e, usage: None, model: None },
        };
        let mut attached_ids: Vec<String> = Vec::new();
        if out.kind == "reply" {
            let (clean, ids) = self.extract_attachments(&out.text);
            out.text = clean;
            attached_ids = ids;
        }
        let dt = t0.elapsed().as_secs_f64();
        if out.kind == "reply" {
            self.log(&format!("-> reply in {:.1}s ({} chars)", dt, out.text.chars().count()));
        } else {
            self.log(&format!("-> failed in {:.1}s: {}", dt, short(&out.text, 200)));
        }
        let mut fields: Vec<(String, J)> = vec![
            ("kind".into(), J::Str(out.kind.clone())),
            ("text".into(), J::Str(out.text.clone())),
            ("message_id".into(), J::Str(message_id)),
        ];
        if out.kind == "reply" {
            if let Some(u) = &out.usage {
                fields.push((
                    "usage".into(),
                    J::Obj(vec![
                        ("input".into(), J::Num(u.input as f64)),
                        ("output".into(), J::Num(u.output as f64)),
                        ("reasoning".into(), J::Num(u.reasoning as f64)),
                        ("cache_read".into(), J::Num(u.cache_read as f64)),
                        ("cache_write".into(), J::Num(u.cache_write as f64)),
                        ("cost".into(), J::Num(u.cost)),
                    ]),
                ));
            }
            if let Some(m) = &out.model {
                fields.push(("model".into(), J::Str(m.clone())));
            }
            if !attached_ids.is_empty() {
                fields.push(("files".into(), J::Arr(attached_ids.iter().cloned().map(J::Str).collect())));
            }
        }
        self.post_outcome(&session_id, &J::Obj(fields));
    }

    /// Main loop: write the pid file, spawn the adaptive heartbeat thread, register, long-poll the
    /// inbox and handle items. Returns the process exit code.
    fn run(&mut self) -> i32 {
        self.log(&format!(
            "sphere-bridge {} (native rust) -> {} | system={} harness={} cwd={}{}",
            VERSION,
            self.url.display(),
            self.system,
            self.harness,
            self.cwd,
            if self.version.is_empty() { String::new() } else { format!(" | {}", self.version) }
        ));
        self.log(&format!("dashboard: {}/  (line '{}')", self.a.sphere, self.system));
        let pid_path = self.state_dir.join(format!("{}.pid", self.system));
        let _ = fs::write(&pid_path, std::process::id().to_string());
        // last time the inbox long-poll touched the switchboard (that refreshes presence too)
        let last_contact = Arc::new(AtomicU64::new(now_ms()));
        let wait_s = self.a.wait.max(0.0);
        {
            let reg = self.registered.clone();
            let url = self.url.clone();
            let sys = self.system.clone();
            let hb = self.a.heartbeat.max(2.0);
            let lc = last_contact.clone();
            // only send a heartbeat when the inbox poll has been quiet longer than its own cadence
            // plus slack — i.e. while the main loop is busy running a harness
            let skip_ms = ((wait_s * 1000.0) as u64 + 10_000).max(12_000);
            spawn_small("heartbeat", move || heartbeat_loop(reg, url, sys, hb, lc, skip_ms));
        }
        loop {
            if !self.registered.load(Ordering::SeqCst) {
                match self.register() {
                    Reg::Ok => {}
                    Reg::Fatal => {
                        let _ = fs::remove_file(&pid_path);
                        return 2;
                    }
                    Reg::Retry => {
                        thread::sleep(Duration::from_secs(5));
                        continue;
                    }
                }
            }
            let path = format!("/api/bridge/{}/inbox?wait={}", self.system, fmt_num(wait_s));
            last_contact.store(now_ms(), Ordering::Relaxed);
            let res = http_request(&self.url, "GET", &path, None, Duration::from_secs_f64(wait_s + 15.0));
            last_contact.store(now_ms(), Ordering::Relaxed);
            match res {
                Err(e) => {
                    self.registered.store(false, Ordering::SeqCst);
                    self.log(&format!("switchboard unreachable ({}) - retrying in 3s", short(&e, 100)));
                    thread::sleep(Duration::from_secs(3));
                }
                Ok((404, _)) => {
                    self.log("line is not registered on the switchboard - re-registering");
                    self.registered.store(false, Ordering::SeqCst);
                }
                Ok((200, body)) => match parse_json(&body) {
                    Ok(j) => {
                        let line_model: Option<String> =
                            j.get("model").and_then(|v| v.as_str()).map(|s| s.to_string());
                        if let Some(items) = j.get("items").and_then(|v| v.as_arr()) {
                            for item in items.clone() {
                                self.handle_item(&item, line_model.as_deref());
                            }
                        }
                    }
                    Err(_) => {
                        self.log("inbox: could not parse the response");
                        thread::sleep(Duration::from_secs(1));
                    }
                },
                Ok((st, b)) => {
                    self.log(&format!("inbox error ({}): {}", st, short(&b, 160)));
                    thread::sleep(Duration::from_secs(2));
                }
            }
        }
    }
}

/// `provider/id#variant` -> the label the harness CLI expects (`id`).
fn model_label(refstr: &str) -> Option<String> {
    if refstr.is_empty() {
        return None;
    }
    let base = refstr.split('#').next().unwrap_or(refstr);
    Some(match base.split_once('/') {
        Some((_, id)) => id.to_string(),
        None => base.to_string(),
    })
}

/// Resolve an executable on `PATH` (PATHEXT-aware on Windows).
fn find_on_path(exe: &str) -> Option<PathBuf> {
    let path_var = env::var_os("PATH")?;
    let exts: Vec<&str> = if cfg!(windows) {
        vec!["", ".exe", ".cmd", ".bat", ".com"]
    } else {
        vec![""]
    };
    for dir in env::split_paths(&path_var) {
        for e in &exts {
            let cand = dir.join(format!("{}{}", exe, e));
            if cand.is_file() {
                return Some(cand);
            }
        }
    }
    None
}

/// Heartbeat thread: only sends a heartbeat when the inbox long-poll has been quiet for longer
/// than its own cadence + slack (i.e. while a harness task is running).
fn heartbeat_loop(
    registered: Arc<AtomicBool>,
    url: Url,
    system: String,
    interval: f64,
    last_contact: Arc<AtomicU64>,
    skip_ms: u64,
) {
    let path = format!("/api/bridge/{}/heartbeat", system);
    loop {
        thread::sleep(Duration::from_secs_f64(interval));
        if !registered.load(Ordering::SeqCst) {
            continue;
        }
        // The inbox long-poll already refreshes presence while the main loop is polling, so the
        // heartbeat only needs to speak up once that poll has gone quiet (harness task running).
        if now_ms().saturating_sub(last_contact.load(Ordering::Relaxed)) < skip_ms {
            continue;
        }
        match http_request(&url, "POST", &path, Some("{}"), Duration::from_secs(10)) {
            Ok((404, _)) => registered.store(false, Ordering::SeqCst),
            _ => {}
        }
    }
}

// =================================================================================================
// Install / uninstall (per-user service)
// =================================================================================================
/// Where the installed binary lives (`~/.local/share/sphere-bridge`, `%LOCALAPPDATA%\sphere-bridge`
/// on Windows).
fn default_install_dir() -> PathBuf {
    if cfg!(windows) {
        let base = env::var_os("LOCALAPPDATA")
            .map(PathBuf::from)
            .unwrap_or_else(|| home_dir().join("AppData").join("Local"));
        base.join("sphere-bridge")
    } else {
        home_dir().join(".local").join("share").join("sphere-bridge")
    }
}

/// The installed binary file name (`sphere-bridge` / `sphere-bridge.exe`).
fn exe_name() -> &'static str {
    if cfg!(windows) { "sphere-bridge.exe" } else { "sphere-bridge" }
}

/// Per-line service / unit name: `sphere-bridge-<system>`.
fn service_name(system: &str) -> String {
    format!("sphere-bridge-{}", system)
}

#[cfg(all(unix, not(target_os = "macos")))]
/// Quote one ExecStart argument for a systemd unit file when needed.
fn systemd_quote(arg: &str) -> String {
    if !arg.is_empty() && arg.chars().all(|c| c.is_ascii_alphanumeric() || "/._-:+@".contains(c)) {
        arg.to_string()
    } else {
        format!("\"{}\"", arg.replace('\\', "\\\\").replace('"', "\\\""))
    }
}

#[cfg(target_os = "macos")]
/// Escape text for a LaunchAgent plist.
fn xml_escape(s: &str) -> String {
    s.replace('&', "&amp;").replace('<', "&lt;").replace('>', "&gt;").replace('"', "&quot;")
}

#[cfg(windows)]
/// Quote one argument for a Windows command line (backslash/quote rules).
fn win_quote(arg: &str) -> String {
    if !arg.is_empty() && !arg.contains(' ') && !arg.contains('\t') && !arg.contains('"') {
        arg.to_string()
    } else {
        let mut o = String::from("\"");
        let mut bs = 0usize;
        for ch in arg.chars() {
            if ch == '\\' {
                bs += 1;
            } else if ch == '"' {
                o.push_str(&"\\".repeat(bs * 2 + 1));
                o.push('"');
                bs = 0;
            } else {
                o.push_str(&"\\".repeat(bs));
                bs = 0;
                o.push(ch);
            }
        }
        o.push_str(&"\\".repeat(bs * 2));
        o.push('"');
        o
    }
}

#[cfg(windows)]
/// Join argv into a Windows command line.
fn cmdline_join(argv: &[String]) -> String {
    argv.iter().map(|a| win_quote(a)).collect::<Vec<_>>().join(" ")
}

/// Run a command capturing `(exit_code, combined_output)`; kills it after `timeout_secs`
/// (124 on timeout, 127 on spawn failure).
fn run_quiet(argv: &[String], timeout_secs: u64) -> (i32, String) {
    let mut cmd = Command::new(&argv[0]);
    cmd.args(&argv[1..]);
    cmd.stdin(Stdio::null()).stdout(Stdio::piped()).stderr(Stdio::piped());
    let mut child = match cmd.spawn() {
        Ok(c) => c,
        Err(e) => return (127, e.to_string()),
    };
    let deadline = Instant::now() + Duration::from_secs(timeout_secs.max(2));
    loop {
        match child.try_wait() {
            Ok(Some(st)) => {
                let mut out = String::new();
                if let Some(mut so) = child.stdout.take() {
                    let mut v = Vec::new();
                    let _ = so.read_to_end(&mut v);
                    out.push_str(&String::from_utf8_lossy(&v));
                }
                if let Some(mut se) = child.stderr.take() {
                    let mut v = Vec::new();
                    let _ = se.read_to_end(&mut v);
                    out.push_str(&String::from_utf8_lossy(&v));
                }
                return (st.code().unwrap_or(1), out.trim().to_string());
            }
            Ok(None) => {
                if Instant::now() >= deadline {
                    let _ = child.kill();
                    let _ = child.wait();
                    return (124, "timeout".into());
                }
                thread::sleep(Duration::from_millis(30));
            }
            Err(e) => return (127, e.to_string()),
        }
    }
}

/// Ask `/api/state` about a line: `Some((harness, online, exists))`, or `None` when unreachable or not registered.
fn check_line(sphere: &str, system: &str) -> Option<(String, bool, bool)> {
    let url = parse_url(sphere).ok()?;
    let (st, body) = http_request(&url, "GET", "/api/state", None, Duration::from_secs(6)).ok()?;
    if st != 200 {
        return None;
    }
    let j = parse_json(&body).ok()?;
    for s in j.get("systems").and_then(|v| v.as_arr())?.iter() {
        if s.get("id").and_then(|v| v.as_str()) == Some(system) {
            let harness = s.get("harness").and_then(|v| v.as_str()).unwrap_or("opencode").to_string();
            let online = s.get("online").and_then(|v| v.as_bool()).unwrap_or(false);
            let exists = true;
            return Some((harness, online, exists));
        }
    }
    None
}

/// Compute `(system, state_dir, config_path)` for an install (keeps the `--config` path when given).
fn install_paths(a: &Args) -> (String, PathBuf, PathBuf) {
    let system = a.system.trim().to_ascii_lowercase();
    let state_dir = match abs_path(&a.state_dir) {
        Ok(p) => PathBuf::from(p),
        Err(_) => expand_home(&a.state_dir),
    };
    let config_path = match &a.config {
        Some(c) => match abs_path(c) {
            Ok(p) => PathBuf::from(p),
            Err(_) => expand_home(c),
        },
        None => state_dir.join(format!("{}.config.json", system)),
    };
    (system, state_dir, config_path)
}

/// Serialize the config file the installed service will run from (same schema as sphere_bridge.py).
fn config_json(a: &Args, system: &str, state_dir: &str, cwd: &str) -> String {
    let opt = |v: &Option<String>| match v {
        Some(s) => J::Str(s.clone()),
        None => J::Null,
    };
    let j = J::Obj(vec![
        ("sphere".into(), J::Str(a.sphere.clone())),
        ("system".into(), J::Str(system.to_string())),
        ("harness".into(), J::Str(a.harness.clone())),
        ("introduction".into(), opt(&a.introduction)),
        ("label".into(), opt(&a.label)),
        ("tags".into(), J::Str(a.tags.clone())),
        ("provider".into(), opt(&a.provider)),
        ("models".into(), J::Str(a.models.clone())),
        ("cwd".into(), J::Str(cwd.to_string())),
        ("bin".into(), opt(&a.bin)),
        ("command_json".into(), opt(&a.command_json)),
        ("auto_approve".into(), J::Bool(a.auto_approve)),
        ("extra_args".into(), opt(&a.extra_args)),
        ("state_dir".into(), J::Str(state_dir.to_string())),
        ("history_chars".into(), J::Num(a.history_chars as f64)),
        ("timeout".into(), J::Num(a.timeout)),
        ("wait".into(), J::Num(a.wait)),
        ("heartbeat".into(), J::Num(a.heartbeat)),
        ("verbose".into(), J::Bool(a.verbose)),
    ]);
    to_json(&j)
}

/// Start the bridge detached in the background running from a config file, logging to `log_path`.
fn spawn_detached(exe: &Path, config: &Path, log_path: &Path) -> Result<(), String> {
    if let Some(parent) = log_path.parent() {
        let _ = fs::create_dir_all(parent);
    }
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        let base = 0x00000008u32 | 0x00000200u32; // DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
        let breakaway = 0x01000000u32; // CREATE_BREAKAWAY_FROM_JOB
        // each attempt opens its own log handles (a failed spawn consumes its stdio handles)
        let try_spawn = |flags: u32| -> std::io::Result<std::process::Child> {
            let f = OpenOptions::new().append(true).create(true).open(log_path)?;
            let f2 = f.try_clone()?;
            let mut cmd = Command::new(exe);
            cmd.arg("--config").arg(config);
            cmd.stdin(Stdio::null()).stdout(Stdio::from(f)).stderr(Stdio::from(f2));
            cmd.creation_flags(flags).spawn()
        };
        match try_spawn(base | breakaway) {
            Ok(_) => Ok(()),
            // the caller's job object doesn't allow breakaway: detach within it instead
            Err(_) => try_spawn(base).map(|_| ()).map_err(|e| format!("spawn: {e}")),
        }
    }
    #[cfg(not(windows))]
    {
        let shq = |s: &str| format!("'{}'", s.replace('\'', "'\\''"));
        let script = format!(
            "nohup {} --config {} >> {} 2>&1 &",
            shq(&exe.to_string_lossy()),
            shq(&config.to_string_lossy()),
            shq(&log_path.to_string_lossy())
        );
        Command::new("sh")
            .arg("-c")
            .arg(script)
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .map(|_| ())
            .map_err(|e| format!("spawn: {e}"))
    }
}

/// Guard against killing an unrelated process that reused a stale pid.
fn looks_like_bridge(pid: u32) -> bool {
    #[cfg(windows)]
    {
        let out = Command::new("tasklist")
            .args(["/FI", &format!("PID eq {}", pid), "/FO", "CSV", "/NH"])
            .output();
        return match out {
            Ok(o) => String::from_utf8_lossy(&o.stdout).to_lowercase().contains("sphere-bridge"),
            Err(_) => false,
        };
    }
    #[cfg(not(windows))]
    {
        if let Ok(cmd) = fs::read(format!("/proc/{}/cmdline", pid)) {
            if String::from_utf8_lossy(&cmd).contains("sphere-bridge") {
                return true;
            }
        }
        if let Ok(o) = Command::new("ps").args(["-p", &pid.to_string(), "-o", "command="]).output() {
            return String::from_utf8_lossy(&o.stdout).contains("sphere-bridge");
        }
        false
    }
}

/// Terminate a pid (best effort; used for detached fallbacks).
fn kill_pid(pid: u32) {
    #[cfg(windows)]
    {
        let _ = Command::new("taskkill").args(["/PID", &pid.to_string(), "/F"]).output();
    }
    #[cfg(not(windows))]
    {
        let _ = Command::new("kill").arg(pid.to_string()).output();
    }
}

/// Implement `--install`: copy the binary, write the config, install + start the per-user service
/// and verify the line is online. Returns exit code 0 (online), 1 (failed) or 2 (rejected).
fn install_line(a: &Args) -> i32 {
    let (system, state_dir, config_path) = install_paths(a);
    let install_dir = default_install_dir();
    let target_exe = install_dir.join(exe_name());
    let source_exe = match env::current_exe() {
        Ok(p) => p,
        Err(e) => {
            println!("install failed: cannot locate own binary: {e}");
            return 1;
        }
    };
    let cwd = match abs_path(&a.cwd) {
        Ok(c) => c,
        Err(e) => {
            println!("install failed: {e}");
            return 1;
        }
    };
    if !Path::new(&cwd).is_dir() {
        println!("install failed: --cwd is not a directory: {}", cwd);
        return 1;
    }
    let cmd = vec![target_exe.to_string_lossy().to_string(), "--config".into(), config_path.to_string_lossy().to_string()];
    let log_path = state_dir.join(format!("{}.log", system));
    let name = service_name(&system);

    if a.dry_run {
        println!("dry-run: nothing changed");
        println!("  line        : {} ({})", system, a.harness);
        println!("  binary copy : {} -> {}", source_exe.display(), target_exe.display());
        println!("  config      : {}", config_path.display());
        #[cfg(windows)]
        {
            let vbs = install_dir.join(format!("{}.vbs", name));
            println!("  service     : windows-run-key ({})", name);
            println!("    file      : {} (hidden launcher)", vbs.display());
            println!("    registry  : HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run  value {} = wscript.exe \"{}\"", name, vbs.display());
            println!("    start     : detached background process: {}", cmdline_join(&cmd));
            println!("    logs      : type {}", log_path.display());
        }
        #[cfg(target_os = "macos")]
        {
            let plist = home_dir().join("Library").join("LaunchAgents").join(format!("com.{}.plist", name));
            println!("  service     : launchd ({})", name);
            println!("    file      : {}", plist.display());
            println!("    run       : launchctl load -w {}", plist.display());
        }
        #[cfg(all(unix, not(target_os = "macos")))]
        {
            let unit = home_dir().join(".config").join("systemd").join("user").join(format!("{}.service", name));
            println!("  service     : systemd-user ({})", name);
            println!("    file      : {}", unit.display());
            println!("    run       : systemctl --user daemon-reload && systemctl --user enable --now {}.service", name);
            println!("    logs      : journalctl --user -u {} -f", name);
        }
        return 0;
    }

    if let Err(e) = fs::create_dir_all(&install_dir) {
        println!("install failed: cannot create {}: {e}", install_dir.display());
        return 1;
    }
    let same = fs::canonicalize(&source_exe).ok() == fs::canonicalize(&target_exe).ok();
    if !same {
        if let Err(e) = fs::copy(&source_exe, &target_exe) {
            println!("install failed: copy binary: {e}");
            return 1;
        }
    }
    if let Some(parent) = config_path.parent() {
        let _ = fs::create_dir_all(parent);
    }
    if let Err(e) = fs::write(&config_path, config_json(a, &system, &state_dir.to_string_lossy(), &cwd)) {
        println!("install failed: write config: {e}");
        return 1;
    }

    let mut service_ok = false;
    #[cfg(windows)]
    let mut kind: &'static str = "windows-run-key";
    #[cfg(target_os = "macos")]
    let mut kind: &'static str = "launchd";
    #[cfg(all(unix, not(target_os = "macos")))]
    let mut kind: &'static str = "systemd-user";
    let mut stop_cmds: Vec<Vec<String>> = Vec::new();
    let mut temp_files: Vec<PathBuf> = Vec::new();

    #[cfg(windows)]
    {
        let vbs = install_dir.join(format!("{}.vbs", name));
        let run_cmd = format!("\"{}\" --config \"{}\"", target_exe.display(), config_path.display());
        let vbs_body = format!(
            "Set s = CreateObject(\"WScript.Shell\")\r\ns.Run \"{}\", 0, False\r\n",
            run_cmd.replace('"', "\"\"")
        );
        let reg_data = format!("wscript.exe \"{}\"", vbs.display());
        if fs::write(&vbs, vbs_body).is_ok() {
            let (rc, out) = run_quiet(
                &[
                    "reg".into(), "add".into(), "HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run".into(),
                    "/v".into(), name.clone(), "/t".into(), "REG_SZ".into(), "/d".into(), reg_data, "/f".into(),
                ],
                20,
            );
            if rc == 0 {
                service_ok = true;
                let vbs_str = vbs.to_string_lossy().to_string();
                stop_cmds.push(vec!["reg".into(), "delete".into(), "HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run".into(), "/v".into(), name.clone(), "/f".into()]);
                stop_cmds.push(vec!["cmd".into(), "/c".into(), "del".into(), "/q".into(), vbs_str]);
                temp_files.push(vbs);
            } else {
                println!("could not add the logon entry ({}); the line will not auto-start after a reboot", short(&out, 160));
            }
        }
    }
    #[cfg(target_os = "macos")]
    {
        let plist = home_dir().join("Library").join("LaunchAgents").join(format!("com.{}.plist", name));
        let args_xml: String = cmd.iter().map(|c| format!("        <string>{}</string>\n", xml_escape(c))).collect();
        let content = format!(
            "<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n<!DOCTYPE plist PUBLIC \"-//Apple//DTD PLIST 1.0//EN\" \"http://www.apple.com/DTDs/PropertyList-1.0.dtd\">\n<plist version=\"1.0\">\n<dict>\n    <key>Label</key><string>com.{name}</string>\n    <key>ProgramArguments</key>\n    <array>\n{args_xml}    </array>\n    <key>RunAtLoad</key><true/>\n    <key>KeepAlive</key><true/>\n    <key>StandardOutPath</key><string>{log}</string>\n    <key>StandardErrorPath</key><string>{log}</string>\n</dict>\n</plist>\n",
            log = xml_escape(&log_path.to_string_lossy())
        );
        if fs::create_dir_all(plist.parent().unwrap()).is_ok() && fs::write(&plist, content).is_ok() {
            let (rc, out) = run_quiet(&["launchctl".into(), "load".into(), "-w".into(), plist.to_string_lossy().to_string()], 20);
            if rc == 0 {
                service_ok = true;
                temp_files.push(plist.clone());
                stop_cmds.push(vec!["launchctl".into(), "unload".into(), "-w".into(), plist.to_string_lossy().to_string()]);
            } else {
                println!("launchctl refused the unit ({}); falling back to a detached process", short(&out, 200));
                let _ = fs::remove_file(&plist);
            }
        }
    }
    #[cfg(all(unix, not(target_os = "macos")))]
    {
        if find_on_path("systemctl").is_some() {
            let unit_dir = home_dir().join(".config").join("systemd").join("user");
            let unit = unit_dir.join(format!("{}.service", name));
            let exec_line = cmd.iter().map(|c| systemd_quote(c)).collect::<Vec<_>>().join(" ");
            let content = format!(
                "[Unit]\nDescription=agent bridge line {system} (Mother Sphere)\nAfter=network-online.target\n\n[Service]\nType=simple\nExecStart={exec_line}\nRestart=always\nRestartSec=5\n\n[Install]\nWantedBy=default.target\n"
            );
            if fs::create_dir_all(&unit_dir).is_ok() && fs::write(&unit, content).is_ok() {
                let (rc1, _) = run_quiet(&["systemctl".into(), "--user".into(), "daemon-reload".into()], 30);
                let (rc2, out2) = if rc1 == 0 {
                    run_quiet(&["systemctl".into(), "--user".into(), "enable".into(), "--now".into(), format!("{}.service", name)], 30)
                } else {
                    (rc1, String::new())
                };
                if rc2 == 0 {
                    service_ok = true;
                    stop_cmds.push(vec!["systemctl".into(), "--user".into(), "disable".into(), "--now".into(), format!("{}.service", name)]);
                    stop_cmds.push(vec!["rm".into(), "-f".into(), unit.to_string_lossy().to_string()]);
                } else {
                    println!("service manager refused the unit ({}); falling back to a detached process", short(&out2, 200));
                    let _ = fs::remove_file(&unit);
                }
            }
        }
    }
    let _ = &temp_files;

    // On Windows the Run-key entry only starts the line at the next logon, so always start it now.
    // Elsewhere we only get here when no service manager took it (detached fallback).
    let need_spawn = if cfg!(windows) { true } else { !service_ok };
    if need_spawn {
        if !service_ok {
            kind = "detached";
        }
        if let Err(e) = spawn_detached(&target_exe, &config_path, &log_path) {
            println!("could not start the bridge: {e}");
            return 1;
        }
    }

    let deadline = Instant::now() + Duration::from_secs(25);
    let mut line: Option<(String, bool, bool)> = None;
    loop {
        if let Some((harness, online, _)) = check_line(&a.sphere, &system) {
            if harness.starts_with("bridge") && online {
                line = Some((harness, online, true));
                break;
            }
            if !harness.starts_with("bridge") {
                println!(
                    "install failed: line id '{}' is already registered as an OpenCode line (harness={}) - pick another --system id",
                    system, harness
                );
                stop_line(&system, &stop_cmds, &state_dir);
                return 1;
            }
        }
        if Instant::now() >= deadline {
            break;
        }
        thread::sleep(Duration::from_millis(500));
    }
    let line = match line {
        Some(l) => l,
        None => {
            println!("install incomplete: '{}' did not come online within 25s", system);
            println!("  check logs: {}", if kind == "systemd-user" { format!("journalctl --user -u {} -f", name) } else { format!("{}", log_path.display()) });
            println!("  config    : {}", config_path.display());
            return 1;
        }
    };
    println!("installed: line '{}' is ONLINE on {}", system, a.sphere);
    println!("  harness : {}", line.0);
    println!("  service : {} ({})", name, kind);
    println!("  config  : {}", config_path.display());
    println!("  logs    : {}", if kind == "systemd-user" { format!("journalctl --user -u {} -f", name) } else { format!("{}", log_path.display()) });
    println!("dashboard : {}/", a.sphere.trim_end_matches('/'));
    0
}

/// Stop the installed service/pid for a line (runs the platform stop commands, then the pid-file fallback).
fn stop_line(system: &str, stop_cmds: &[Vec<String>], state_dir: &Path) {
    for c in stop_cmds {
        let (rc, out) = run_quiet(c, 30);
        if rc != 0 && !out.is_empty() {
            eprintln!("  stop command returned {}: {}", rc, short(&out, 120));
        }
    }
    let pid_path = state_dir.join(format!("{}.pid", system));
    if let Ok(text) = fs::read_to_string(&pid_path) {
        if let Ok(pid) = text.trim().parse::<u32>() {
            if looks_like_bridge(pid) {
                kill_pid(pid);
            }
        }
    }
    let _ = fs::remove_file(&pid_path);
}

/// Implement `--uninstall`: stop the service, remove service files + config and unregister the line.
fn uninstall_line(a: &Args) -> i32 {
    let (system, state_dir, config_path) = install_paths(a);
    let name = service_name(&system);
    let install_dir = default_install_dir();
    let target_exe = install_dir.join(exe_name());
    let cmd = vec![target_exe.to_string_lossy().to_string(), "--config".into(), config_path.to_string_lossy().to_string()];
    let _ = cmd;
    let mut files: Vec<PathBuf> = Vec::new();
    let mut stop_cmds: Vec<Vec<String>> = Vec::new();
    #[cfg(windows)]
    {
        files.push(install_dir.join(format!("{}.vbs", name)));
        stop_cmds.push(vec!["reg".into(), "delete".into(), "HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run".into(), "/v".into(), name.clone(), "/f".into()]);
    }
    #[cfg(target_os = "macos")]
    {
        let plist = home_dir().join("Library").join("LaunchAgents").join(format!("com.{}.plist", name));
        stop_cmds.push(vec!["launchctl".into(), "unload".into(), "-w".into(), plist.to_string_lossy().to_string()]);
        files.push(plist);
    }
    #[cfg(all(unix, not(target_os = "macos")))]
    {
        files.push(home_dir().join(".config").join("systemd").join("user").join(format!("{}.service", name)));
        stop_cmds.push(vec!["systemctl".into(), "--user".into(), "disable".into(), "--now".into(), format!("{}.service", name)]);
        stop_cmds.push(vec!["systemctl".into(), "--user".into(), "daemon-reload".into()]);
    }

    if a.dry_run {
        println!("dry-run: nothing changed");
        println!("  stop      : {}", if stop_cmds.is_empty() { format!("process from {}.pid", state_dir.join(&system).display()) } else { stop_cmds.iter().map(|c| c.join(" ")).collect::<Vec<_>>().join("; ") });
        for f in &files {
            println!("  remove    : {}", f.display());
        }
        println!("  remove    : {}", config_path.display());
        println!("  unregister: POST {}/api/bridge/{}/unregister", a.sphere.trim_end_matches('/'), system);
        return 0;
    }

    stop_line(&system, &stop_cmds, &state_dir);
    for f in &files {
        let _ = fs::remove_file(f);
    }
    let _ = fs::remove_file(&config_path);
    let mut notes: Vec<String> = vec!["stopped bridge / removed service files".into(), format!("removed {}", config_path.display())];
    if let Ok(url) = parse_url(&a.sphere) {
        let path = format!("/api/bridge/{}/unregister", system);
        match http_request(&url, "POST", &path, Some("{}"), Duration::from_secs(8)) {
            Ok((200, _)) => notes.push("unregistered from the switchboard".into()),
            Ok((st, _)) => notes.push(format!("unregister returned HTTP {}", st)),
            Err(e) => notes.push(format!("could not reach the switchboard to unregister ({})", short(&e, 80))),
        }
    }
    println!("uninstalled: line '{}'", system);
    for n in notes {
        println!("  {}", n);
    }
    0
}

// =================================================================================================
// main
// =================================================================================================
/// Parse `--help` / `--version` / args and dispatch to install, uninstall or the bridge loop.
/// Returns the process exit code.
fn real_main() -> i32 {
    let raw: Vec<String> = env::args().skip(1).collect();
    if raw.iter().any(|a| a == "--help" || a == "-h") {
        print!("{}", help_text());
        return 0;
    }
    if raw.iter().any(|a| a == "--version") {
        println!("sphere-bridge {} (native rust, zero dependencies)", VERSION);
        return 0;
    }
    let args = match parse_args(&raw) {
        Ok(a) => a,
        Err(e) => {
            eprintln!("error: {}", e);
            return 2;
        }
    };
    if args.install && args.uninstall {
        eprintln!("error: choose either --install or --uninstall");
        return 2;
    }
    if args.install || args.uninstall {
        if args.system.trim().is_empty() {
            eprintln!("error: --system is required");
            return 2;
        }
        if args.install && args.harness.trim().is_empty() {
            eprintln!("error: --harness is required with --install");
            return 2;
        }
        return if args.install { install_line(&args) } else { uninstall_line(&args) };
    }
    if args.system.trim().is_empty() {
        eprintln!("error: --system is required (or pass --config)");
        return 2;
    }
    if args.harness.trim().is_empty() {
        eprintln!("error: --harness is required (or pass --config)");
        return 2;
    }
    match Bridge::new(args) {
        Ok(mut b) => b.run(),
        Err(e) => {
            eprintln!("error: {}", e);
            2
        }
    }
}

/// Process entry point: exit with `real_main()`'s code.
fn main() {
    std::process::exit(real_main());
}
