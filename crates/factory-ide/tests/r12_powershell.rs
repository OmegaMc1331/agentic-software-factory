#![cfg(windows)]

use factory_files::{FileService, Limits};
use factory_ide::{IdeManager, IdeStore, ToolProfile};
use factory_runtime::{DevelopmentTerminal, RuntimeBudget, TerminalSubscription};
use serde::Serialize;
use serde_json::{json, Value};
use std::io::{Read, Write};
use std::os::windows::fs::MetadataExt;
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::{Duration, Instant};

#[path = "support/terminal_stream.rs"]
mod terminal_stream;
use terminal_stream::TerminalStream;

const MAX_TAP: usize = 128 * 1024;
const WAIT: Duration = Duration::from_secs(10);
const READY: &[u8] = b"__R12_READY__";
const PROMPT: &[u8] = b"__R12_PROMPT__";
const RESULT: &[u8] = b"__R12_RESULT__";
const FINISHED: &[u8] = b"__R12_FINISHED__";
const AUX: &[u8] = b"__R12_AUX__";
const DENIED: &[u8] = b"__R12_ROOT_DENIED__";
const SENTINEL: &str = "ASF_R11_POWERSHELL_SYNTHETIC_TOKEN";

#[derive(Clone, Copy)]
struct Variant {
    operation: &'static str,
    gate: &'static [u8],
    enter: &'static [u8],
    split: bool,
    basic_editor: bool,
    positive: bool,
}

impl Variant {
    fn select(name: &str) -> Option<Self> {
        let mut v = Self {
            operation: "input",
            gate: PROMPT,
            enter: b"\r\n",
            split: false,
            basic_editor: false,
            positive: false,
        };
        match name {
            "input-startup-crlf" => v.gate = READY,
            "input-prompt-crlf" => (),
            "input-prompt-cr" => v.enter = b"\r",
            "input-prompt-split-cr" => {
                v.enter = b"\r";
                v.split = true;
            }
            "input-prompt-basic" => v.basic_editor = true,
            "environment" => v.operation = "environment",
            "credential-filter" => v.operation = "credential",
            "credential-positive" => {
                v.operation = "credential";
                v.positive = true;
            }
            "file-write" => v.operation = "write",
            "file-read" => v.operation = "read",
            "file-missing" => v.operation = "missing",
            "file-unexpected" => v.operation = "unexpected",
            "transport" => v.operation = "transport",
            _ => return None,
        }
        Some(v)
    }
}

fn contains(bytes: &[u8], marker: &[u8]) -> bool {
    bytes.windows(marker.len()).any(|window| window == marker)
}

// SGR changes presentation only. Preserve line breaks and all cursor-moving
// sequences so unrelated cells cannot be joined into a result marker.
fn without_sgr(bytes: &[u8]) -> Vec<u8> {
    let mut result = Vec::with_capacity(bytes.len());
    let mut index = 0;
    while index < bytes.len() {
        if bytes[index..].starts_with(b"\x1b[") {
            let span = &bytes[index + 2..(index + 26).min(bytes.len())];
            if let Some(end) = span
                .iter()
                .position(|byte| !byte.is_ascii_digit() && !matches!(byte, b';' | b':'))
                .filter(|&end| span[end] == b'm')
            {
                index += 3 + end;
                continue;
            }
        }
        result.push(bytes[index]);
        index += 1;
    }
    result
}

#[derive(Default)]
struct Tap {
    bytes: Vec<u8>,
    cursor: TerminalStream,
    queries: usize,
    responses: usize,
    live_chunks: usize,
    snapshot_bytes: usize,
}

impl Tap {
    fn append(&mut self, data: &[u8]) -> Result<usize, &'static str> {
        if self.bytes.len() + data.len() > MAX_TAP {
            return Err("output_limit");
        }
        let (queries, _) = self.cursor.observe(Some(data), RESULT);
        self.queries += queries;
        if self.queries > 4096 {
            return Err("output_limit");
        }
        self.bytes.extend_from_slice(data);
        Ok(queries)
    }

    fn has(&self, marker: &[u8]) -> bool {
        contains(&self.bytes, marker) || contains(&without_sgr(&self.bytes), marker)
    }

    fn receive(&mut self, process: &DevelopmentTerminal, data: &[u8]) -> Result<(), &'static str> {
        for _ in 0..self.append(data)? {
            process.write(b"\x1b[1;1R").map_err(|_| "cursor_write")?;
            self.responses += 1;
        }
        Ok(())
    }

    async fn wait(
        &mut self,
        process: &DevelopmentTerminal,
        sub: &mut TerminalSubscription,
        marker: &[u8],
        timeout: &'static str,
    ) -> Result<(), &'static str> {
        tokio::time::timeout(WAIT, async {
            while !self.has(marker) {
                if self.has(DENIED) {
                    return Err("root_denied");
                }
                let chunk = sub.receiver.recv().await.ok_or("stream_closed")?;
                self.live_chunks += 1;
                self.receive(process, &chunk)?;
            }
            Ok(())
        })
        .await
        .map_err(|_| timeout)?
    }
}

struct Fixture {
    _temp: tempfile::TempDir,
    root: PathBuf,
    ide: IdeManager,
    root_id: String,
}

fn fixture() -> Result<Fixture, &'static str> {
    let temp = tempfile::tempdir().map_err(|_| "fixture")?;
    let root = temp.path().join("project");
    std::fs::create_dir(&root).map_err(|_| "fixture")?;
    let init = std::process::Command::new("git")
        .args(["init", "--quiet", "--template="])
        .env_remove("GIT_DIR")
        .env_remove("GIT_WORK_TREE")
        .env_remove("GIT_COMMON_DIR")
        .env_remove("GIT_INDEX_FILE")
        .env("GIT_CONFIG_NOSYSTEM", "1")
        .env("GIT_CONFIG_GLOBAL", "NUL")
        .env("GIT_CONFIG_COUNT", "0")
        .arg(&root)
        .output()
        .map_err(|_| "fixture")?;
    if !init.status.success() {
        return Err("fixture");
    }
    let files = Arc::new(
        FileService::new(
            "p_00000000000000000000000000000012",
            &root,
            Limits::default(),
        )
        .map_err(|_| "fixture")?,
    );
    let root_id = files
        .roots()
        .ok()
        .and_then(|roots| roots.first().map(|root| root.id.clone()))
        .ok_or("fixture")?;
    let store = Arc::new(IdeStore::open(&temp.path().join("ide.sqlite3")).map_err(|_| "fixture")?);
    Ok(Fixture {
        _temp: temp,
        root,
        ide: IdeManager::new(
            files,
            store,
            Arc::new(RuntimeBudget::new(8, 8)),
            Arc::new(RuntimeBudget::new(8, 8)),
        ),
        root_id,
    })
}

fn bounded_file(root: &Path, name: &str) -> std::io::Result<Vec<u8>> {
    let path = root.join(name);
    let flags = std::fs::symlink_metadata(&path)?;
    if !flags.is_file() || flags.file_attributes() & 0x400 != 0 || flags.len() > 4096 {
        return Err(std::io::ErrorKind::InvalidData.into());
    }
    let mut bytes = Vec::new();
    std::fs::File::open(path)?
        .take(4097)
        .read_to_end(&mut bytes)?;
    if bytes.len() > 4096 {
        return Err(std::io::ErrorKind::InvalidData.into());
    }
    Ok(bytes)
}

const JOURNAL: &[&str] = &[
    "input_consumed",
    "identity_checked",
    "mode_unavailable",
    "expression_executed",
    "credential_started",
    "sentinel_present",
    "sentinel_absent",
    "write_started",
    "write_completed",
    "write_access_failure",
    "write_io_failure",
    "read_seeded",
    "read_seed_failure",
    "read_started",
    "read_completed",
    "read_unexpected",
    "read_missing",
    "read_access_failure",
    "read_io_failure",
    "transport_executed",
    "marker_prepared",
    "marker_emitted",
    "marker_error",
];

fn journal(root: &Path) -> (&'static str, Vec<&'static str>) {
    let data = match bounded_file(root, "r12-journal.txt") {
        Ok(data) => data,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => return ("missing", vec![]),
        Err(_) => return ("invalid", vec![]),
    };
    let mut observations = Vec::new();
    if !data.ends_with(b"\n") {
        return ("invalid", observations);
    }
    for line in data[..data.len() - 1].split(|byte| *byte == b'\n') {
        let Some(value) = JOURNAL
            .iter()
            .copied()
            .find(|value| value.as_bytes() == line)
        else {
            return ("invalid", vec![]);
        };
        if observations.contains(&value) {
            return ("invalid", vec![]);
        }
        observations.push(value);
    }
    ("observed", observations)
}

#[derive(Serialize)]
struct Observation {
    parent_sentinel: bool,
    root_authorized: bool,
    profile_approved: bool,
    child_running: bool,
    subscribed: bool,
    ready: bool,
    prompt: bool,
    ready_at_submission: bool,
    prompt_at_submission: bool,
    input_writes: u8,
    raw_result: bool,
    sgr_result: bool,
    second_snapshot_result: bool,
    final_marker: bool,
    auxiliary_marker: bool,
    stopped: bool,
    reaped: bool,
    startup_ms: Option<u128>,
    command_ms: Option<u128>,
    cleanup_ms: Option<u128>,
    snapshot_bytes: usize,
    live_chunks: usize,
    cursor_queries: usize,
    cursor_responses: usize,
    journal_state: &'static str,
    journal: Vec<&'static str>,
    proof: &'static str,
    identity: Option<Value>,
    failure: Option<&'static str>,
}

impl Default for Observation {
    fn default() -> Self {
        Self {
            parent_sentinel: std::env::var_os(SENTINEL).is_some(),
            root_authorized: false,
            profile_approved: false,
            child_running: false,
            subscribed: false,
            ready: false,
            prompt: false,
            ready_at_submission: false,
            prompt_at_submission: false,
            input_writes: 0,
            raw_result: false,
            sgr_result: false,
            second_snapshot_result: false,
            final_marker: false,
            auxiliary_marker: false,
            stopped: false,
            reaped: false,
            startup_ms: None,
            command_ms: None,
            cleanup_ms: None,
            snapshot_bytes: 0,
            live_chunks: 0,
            cursor_queries: 0,
            cursor_responses: 0,
            journal_state: "not_run",
            journal: vec![],
            proof: "not_run",
            identity: None,
            failure: None,
        }
    }
}

async fn observe(variant: Variant, row: &mut Observation) -> Result<(), &'static str> {
    let test = fixture()?;
    let root = test.root.canonicalize().map_err(|_| "root_denied")?;
    if test.ide.files.process_root(&test.root_id).ok() != Some(root.clone()) {
        return Err("root_denied");
    }
    row.root_authorized = true;
    let path = factory_git::git_path(&root);
    let root_literal = path.replace('\'', "''");
    let boolean = |on| if on { "$true" } else { "$false" };
    let script = include_str!("support/r12_shell.ps1")
        .replace("__BASIC_EDITOR__", boolean(variant.basic_editor))
        .replace("__POSITIVE_CONTROL__", boolean(variant.positive))
        .replace("__FIXTURE_ROOT__", &root_literal);
    let definitions = root.join("r12-startup.txt");
    std::fs::OpenOptions::new()
        .create_new(true)
        .write(true)
        .open(&definitions)
        .and_then(|mut file| file.write_all(script.as_bytes()))
        .map_err(|_| "fixture")?;
    let definitions = factory_git::git_path(&definitions).replace('\'', "''");
    // Keep the approved -Command argument within the original profile limit.
    // The local fixture definitions create neither the journal nor the proof.
    let bootstrap = format!(". ([ScriptBlock]::Create([IO.File]::ReadAllText('{definitions}')))");
    let executable = PathBuf::from(std::env::var_os("SystemRoot").ok_or("executable")?)
        .join("System32/WindowsPowerShell/v1.0/powershell.exe");
    let profile: ToolProfile = serde_json::from_value(json!({
        "id": "powershell", "name": "PowerShell", "kind": "shell", "executable": executable,
        "arguments": ["-NoLogo", "-NoProfile", "-NoExit", "-Command", &bootstrap],
        "languages": [], "enabled": true
    }))
    .map_err(|_| "profile")?;
    test.ide
        .approve_profile(profile, true)
        .map_err(|_| "profile")?;
    row.profile_approved = true;
    let began = Instant::now();
    let handle = test
        .ide
        .start_terminal(&test.root_id, "powershell", true, 100, 28)
        .map_err(|_| "startup")?;
    let terminal = test.ide.terminal(&handle.id).map_err(|_| "startup")?;
    let process = &terminal.process;
    let mut tap = Tap::default();
    let outcome = async {
        row.child_running = handle.pid != 0 && process.exit_code().is_none();
        if !row.child_running {
            return Err("child_exited");
        }
        let mut sub = process.subscribe().map_err(|_| "subscribe")?;
        row.subscribed = true;
        tap.snapshot_bytes = sub.snapshot.len();
        tap.receive(process, &sub.snapshot)?;
        tap.wait(process, &mut sub, READY, "startup_timeout")
            .await?;
        if variant.gate == PROMPT {
            tap.wait(process, &mut sub, PROMPT, "prompt_timeout")
                .await?;
        }
        row.ready_at_submission = tap.has(READY);
        row.prompt_at_submission = tap.has(PROMPT);
        row.startup_ms = Some(began.elapsed().as_millis());
        let command_time = Instant::now();
        let mut line = format!("AsfR12 {} (6*7)", variant.operation).into_bytes();
        if variant.split {
            process.write(&line).map_err(|_| "input_write")?;
            row.input_writes = 1;
            line.clear();
        }
        line.extend_from_slice(variant.enter);
        process.write(&line).map_err(|_| "input_write")?;
        row.input_writes += 1;
        let waited = tap
            .wait(process, &mut sub, FINISHED, "result_timeout")
            .await;
        row.command_ms = Some(command_time.elapsed().as_millis());
        // A separate subscriber's bounded history can distinguish a missed live
        // observation from a marker absent throughout the exposed PTY output.
        if let Ok(other) = process.subscribe() {
            row.second_snapshot_result = contains(&without_sgr(&other.snapshot), RESULT);
        }
        waited
    }
    .await;
    row.ready = tap.has(READY);
    row.prompt = tap.has(PROMPT);
    row.raw_result = contains(&tap.bytes, RESULT);
    row.sgr_result = contains(&without_sgr(&tap.bytes), RESULT);
    row.auxiliary_marker = tap.has(AUX);
    row.final_marker = tap.has(FINISHED);
    row.snapshot_bytes = tap.snapshot_bytes;
    row.live_chunks = tap.live_chunks;
    row.cursor_queries = tap.queries;
    row.cursor_responses = tap.responses;

    let stop = Instant::now();
    row.stopped = test.ide.stop_terminal(&handle.id).is_ok();
    row.reaped = tokio::time::timeout(WAIT, async {
        while process.exit_code().is_none() {
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
    })
    .await
    .is_ok();
    row.cleanup_ms = Some(stop.elapsed().as_millis());
    (row.journal_state, row.journal) = journal(&root);
    row.identity = bounded_file(&root, "r12-identity.json")
        .ok()
        .and_then(|bytes| serde_json::from_slice(&bytes).ok());
    row.proof = match bounded_file(&root, "terminal-proof.txt") {
        Ok(bytes) if bytes == b"ASFR12 synthetic proof" => "exact",
        Ok(_) => "unexpected",
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => "missing",
        Err(_) => "unreadable",
    };
    if !row.stopped || !row.reaped {
        return Err("cleanup");
    }
    outcome
}

#[tokio::test]
#[ignore = "selected by the D12 diagnostic driver with a fresh process and explicit control"]
async fn r12_native_probe() {
    let name = std::env::var("ASF_R12_PROBE_CASE").ok();
    let variant = name
        .as_deref()
        .and_then(Variant::select)
        .expect("R12 variant unavailable");
    let mut row = Observation::default();
    row.failure = observe(variant, &mut row).await.err();
    // The driver captures this output privately and admits a fixed schema.
    eprintln!(
        "ASF_R12_PROBE:{}",
        serde_json::to_string(&row).expect("R12 serialization")
    );
}

#[test]
fn marker_split_and_multiple_observations() {
    let mut tap = Tap::default();
    tap.append(b"__R12_PRO").unwrap();
    assert!(!tap.has(PROMPT));
    tap.append(b"MPT__\r\n__R12_RESULT__\r\n__R12_AUX__")
        .unwrap();
    assert!(tap.has(PROMPT) && tap.has(RESULT) && tap.has(AUX));
}

#[test]
fn marker_survives_fragmented_sgr_but_not_cursor_motion_or_wrapping() {
    let mut tap = Tap::default();
    tap.append(b"__R12_\x1b[").unwrap();
    assert!(!tap.has(RESULT));
    tap.append(b"31mRESULT__").unwrap();
    assert!(tap.has(RESULT) && !contains(&tap.bytes, RESULT));
    for data in [b"__R12_\x1b[2DRESULT__".as_slice(), b"__R12_\r\nRESULT__"] {
        let mut changed = Tap::default();
        changed.append(data).unwrap();
        assert!(!changed.has(RESULT));
    }
}

#[test]
fn command_echo_cannot_satisfy_markers() {
    let mut tap = Tap::default();
    tap.append(b"AsfR12 input (6*7)\r\n[Console]::WriteLine('__R12_' + 'RESULT__')")
        .unwrap();
    assert!(!tap.has(RESULT));
}

#[test]
fn marker_capture_is_bounded() {
    let mut tap = Tap::default();
    assert_eq!(tap.append(&vec![b'a'; MAX_TAP + 1]), Err("output_limit"));
    assert!(tap.bytes.is_empty());
}
