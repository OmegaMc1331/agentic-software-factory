//! Shared, bounded observations for the three diagnostic terminal paths.

use serde_json::{json, Value};
use std::collections::BTreeMap;
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};

#[path = "../../../factory-ide/tests/support/terminal_stream.rs"]
mod terminal_stream;
use terminal_stream::TerminalStream;

pub const COLS: u16 = 100;
pub const ROWS: u16 = 28;
pub const WAIT: Duration = Duration::from_secs(10);
pub const LIMIT: usize = 128 * 1024;
pub const SENTINEL: &str = "ASF_R11_POWERSHELL_SYNTHETIC_TOKEN";
pub const DIAGNOSTIC_MARKER: &str = "ASF_R13_TERMINAL:";
pub const R11_STARTUP: &str = "[Console]::WriteLine('__ASF_P06_' + 'PS_READY__')";
pub const READY: &str = "__ASF_P06_PS_READY__";
pub const VALUE: &str = "__ASF_R13_VALUE_42__";
pub const INLINE: &str = "[Console]::WriteLine(('__ASF_R13_'+'VALUE_'+(6*7)+'__'))\r\n";
const CURSOR_REPLY: &[u8] = b"\x1b[1;1R";
const MAX_QUERIES: usize = 64;

pub type Diagnostic<T> = Result<T, &'static str>;

pub struct Launch {
    pub root: PathBuf,
    pub shell: PathBuf,
    pub args: [String; 5],
    pub environment: BTreeMap<String, String>,
}

impl Launch {
    pub fn from_fixture(startup: &str) -> Diagnostic<Self> {
        let boundary = PathBuf::from(std::env::var_os("ASF_R13_FIXTURE").ok_or("setup")?);
        let test_area = std::env::temp_dir().canonicalize().map_err(|_| "setup")?;
        let root = boundary
            .join("project")
            .canonicalize()
            .map_err(|_| "setup")?;
        if !root.starts_with(test_area)
            || root.parent() != boundary.canonicalize().ok().as_deref()
            || !guarded_directory(&boundary)
            || !guarded_directory(&boundary.join("project"))
        {
            return Err("setup");
        }
        let shell = PathBuf::from(std::env::var_os("SystemRoot").ok_or("setup")?)
            .join("System32/WindowsPowerShell/v1.0/powershell.exe");
        if !shell.is_file() || std::env::var_os(SENTINEL).is_none() {
            return Err("setup");
        }
        // The driver verifies this key set against the frozen IDE environment
        // implementation and passes the same controlled parent to all paths.
        let mut environment: BTreeMap<_, _> = env_keys()?
            .into_iter()
            .filter_map(|key| std::env::var(&key).ok().map(|value| (key, value)))
            .collect();
        environment.insert("PYTHONUNBUFFERED".into(), "1".into());
        Ok(Self {
            root,
            shell,
            args: ["-NoLogo", "-NoProfile", "-NoExit", "-Command", startup].map(str::to_owned),
            environment,
        })
    }

    pub fn identity(&self, recipe: &str, backend: &str) -> Value {
        json!({
            "recipe": recipe, "backend": backend, "rootBounded": true,
            "parentSentinel": true, "filteredKeyCount": self.environment.len(),
            "rows": ROWS, "cols": COLS, "deadlineMs": WAIT.as_millis(),
            "cursorPolicy": "dsr_home", "frame": "crlf"
        })
    }
}

fn guarded_directory(path: &Path) -> bool {
    use std::os::windows::fs::MetadataExt;
    std::fs::symlink_metadata(path)
        .is_ok_and(|meta| meta.is_dir() && meta.file_attributes() & 0x400 == 0)
}

fn env_keys() -> Diagnostic<Vec<String>> {
    let raw = std::env::var("ASF_R13_FILTERED_KEYS").map_err(|_| "setup")?;
    let keys: Vec<_> = raw.split(',').map(str::to_owned).collect();
    if keys.is_empty()
        || keys.len() > 40
        || keys.iter().any(|key| {
            key.is_empty()
                || key.len() > 40
                || key.eq_ignore_ascii_case(SENTINEL)
                || !key
                    .bytes()
                    .all(|byte| byte.is_ascii_alphanumeric() || b"_()".contains(&byte))
        })
    {
        return Err("setup");
    }
    Ok(keys)
}

pub fn portable_backend() -> &'static str {
    #[link(name = "kernel32")]
    unsafe extern "system" {
        fn GetModuleHandleW(name: *const u16) -> *mut std::ffi::c_void;
    }
    let dll: Vec<_> = "conpty.dll\0".encode_utf16().collect();
    if unsafe { GetModuleHandleW(dll.as_ptr()) }.is_null() {
        "system"
    } else {
        "sideloaded"
    }
}

#[derive(Default)]
pub struct Cleanup {
    pub stopped: bool,
    pub reaped: bool,
    pub output_closed: bool,
    pub exit: Option<u32>,
}

pub trait Session {
    fn initial(&self) -> Vec<u8>;
    fn next(&mut self, timeout: Duration) -> Diagnostic<Vec<u8>>;
    fn send(&mut self, bytes: &[u8]) -> Diagnostic<()>;
    fn snapshot(&self) -> Vec<u8>;
    fn cleanup(&mut self) -> Cleanup;
}

#[derive(Default)]
pub struct Observation {
    pub ready: bool,
    pub attempted: bool,
    pub flushed: bool,
    pub live: bool,
    pub snapshot: bool,
    pub queries: usize,
    pub replies: usize,
    pub output: Vec<u8>,
    pub independent_snapshot: Vec<u8>,
    pub failure: Option<&'static str>,
    pub cleanup: Cleanup,
    pub startup_ms: Option<u128>,
    pub input_ms: Option<u128>,
    pub cleanup_ms: u128,
}

impl Observation {
    pub fn evidence(&self) -> Value {
        json!({
            "started": true, "startupObserved": self.ready,
            "inputAttempted": self.attempted, "inputFlushed": self.flushed,
            "liveResult": self.live, "snapshotResult": self.snapshot,
            "queries": self.queries, "responses": self.replies, "failure": self.failure,
            "startupMs": self.startup_ms, "inputMs": self.input_ms,
            "cleanupMs": self.cleanup_ms, "stopped": self.cleanup.stopped,
            "reaped": self.cleanup.reaped, "outputClosed": self.cleanup.output_closed,
            "childExit": self.cleanup.exit
        })
    }
}

pub fn exercise(
    session: &mut impl Session,
    began: Instant,
    ready: &str,
    input: Option<&str>,
    expected: &[&str],
) -> Observation {
    let mut row = Observation::default();
    let mut stream = TerminalStream::default();
    let outcome = (|| {
        let initial = session.initial();
        ingest(session, &mut row, &mut stream, &initial)?;
        wait(
            session,
            &mut row,
            &mut stream,
            &[ready],
            0,
            "startup_timeout",
        )?;
        row.ready = true;
        row.startup_ms = Some(began.elapsed().as_millis());
        let start = Instant::now();
        let offset = if let Some(command) = input {
            let offset = row.output.len();
            row.attempted = true;
            session
                .send(command.as_bytes())
                .map_err(|_| "input_write")?;
            row.flushed = true;
            offset
        } else {
            0
        };
        let result = wait(
            session,
            &mut row,
            &mut stream,
            expected,
            offset,
            "result_timeout",
        );
        row.live = has_any(&row.output[offset..], expected);
        if input.is_some() {
            row.input_ms = Some(start.elapsed().as_millis());
        }
        row.independent_snapshot = session.snapshot();
        row.snapshot = has_any(&row.independent_snapshot, expected);
        result
    })();
    let cleanup = Instant::now();
    row.cleanup = session.cleanup();
    row.cleanup_ms = cleanup.elapsed().as_millis();
    row.failure = outcome.err();
    if !row.cleanup.stopped || !row.cleanup.reaped || !row.cleanup.output_closed {
        row.failure = Some("cleanup");
    }
    row
}

fn ingest(
    session: &mut impl Session,
    row: &mut Observation,
    stream: &mut TerminalStream,
    bytes: &[u8],
) -> Diagnostic<()> {
    if row.output.len() + bytes.len() > LIMIT {
        return Err("output_limit");
    }
    let (queries, _) = stream.observe(Some(bytes), VALUE.as_bytes());
    row.queries += queries;
    if row.queries > MAX_QUERIES {
        return Err("output_limit");
    }
    for _ in 0..queries {
        session.send(CURSOR_REPLY).map_err(|_| "cursor_write")?;
        row.replies += 1;
    }
    row.output.extend_from_slice(bytes);
    Ok(())
}

fn wait(
    session: &mut impl Session,
    row: &mut Observation,
    stream: &mut TerminalStream,
    markers: &[&str],
    offset: usize,
    timeout: &'static str,
) -> Diagnostic<()> {
    let deadline = Instant::now() + WAIT;
    while !has_any(&row.output[offset..], markers) {
        let left = deadline.saturating_duration_since(Instant::now());
        if left.is_zero() {
            return Err(timeout);
        }
        let data = session.next(left).map_err(|reason| {
            if reason == "deadline" {
                timeout
            } else {
                reason
            }
        })?;
        ingest(session, row, stream, &data)?;
    }
    Ok(())
}

pub fn has_any(bytes: &[u8], markers: &[&str]) -> bool {
    let normalized = without_sgr(bytes);
    markers.iter().any(|marker| {
        normalized
            .windows(marker.len())
            .any(|part| part == marker.as_bytes())
    })
}

// Remove only bounded SGR presentation controls. Cursor movement and wrapping
// remain boundaries between characters. Nothing here prints the byte buffer.
pub fn without_sgr(bytes: &[u8]) -> Vec<u8> {
    let mut out = Vec::with_capacity(bytes.len());
    let mut index = 0;
    while index < bytes.len() {
        if bytes[index..].starts_with(b"\x1b[") {
            let tail = &bytes[index + 2..(index + 26).min(bytes.len())];
            if let Some(end) = tail
                .iter()
                .position(|byte| !(byte.is_ascii_digit() || matches!(byte, b';' | b':')))
                .filter(|&end| tail[end] == b'm')
            {
                index += end + 3;
                continue;
            }
        }
        out.push(bytes[index]);
        index += 1;
    }
    out
}

pub fn launch_failure(case: &str, phase: &'static str) -> Value {
    json!({"case": case, "failure": phase})
}

pub fn display_path(path: &Path) -> String {
    factory_git::git_path(path)
}

#[test]
fn r13_shared_marker_contract() {
    assert!(!has_any(INLINE.as_bytes(), &[VALUE]));
    assert!(has_any(b"\x1b[31m__ASF_R13_VA\x1b[mLUE_42__\r\n", &[VALUE]));
    assert!(!has_any(b"__ASF_R13_VA\x1b[1HLUE_42__", &[VALUE]));
    assert!(!has_any(b"__ASF_R13_VA\r\nLUE_42__", &[VALUE]));
}
