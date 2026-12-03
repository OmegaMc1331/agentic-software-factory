#![cfg(windows)]

use factory_files::{FileService, Limits};
use factory_ide::{IdeManager, IdeStore, ToolProfile};
use factory_runtime::{DevelopmentTerminal, RuntimeBudget, TerminalSubscription};
use serde_json::{json, Value};
use std::os::windows::fs::MetadataExt;
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::{Duration, Instant};

#[path = "support/terminal_stream.rs"]
mod terminal_stream;
use terminal_stream::TerminalStream;

const READY: &[u8] = b"__ASF_P06_PS_READY__";
const START: &str = "[Console]::WriteLine('__ASF_P06_' + 'PS_READY__')";
const END: &[u8] = b"__R14_END_1__";
const LIMIT: usize = 128 * 1024;
const SENTINEL: &str = "ASF_R11_POWERSHELL_SYNTHETIC_TOKEN";
type Fixed<T> = Result<T, &'static str>;

const FIELDS: &[(&str, u32)] = &[
    ("ENTRY", 1),
    ("BEFORE", 1),
    ("RETURN", 1),
    ("VALUE", 2),
    ("ERROR", 5),
    ("END", 1),
    ("INJECTED", 1),
    ("IMPORT_BEGIN", 1),
    ("IMPORT_RETURN", 1),
    ("IMPORT_ID", 1),
    ("IMPORT_ERROR", 5),
    ("INVENTORY_BEGIN", 1),
    ("BEFORE_LOADED", 1),
    ("AFTER_BEGIN", 1),
    ("AFTER_LOADED", 1),
    ("INVENTORY_ERROR", 5),
    ("SEARCH_OVERRIDE", 1),
    ("AUTO", 4),
];

fn strip_sgr(bytes: &[u8]) -> Vec<u8> {
    let mut safe = Vec::with_capacity(bytes.len());
    let mut offset = 0;
    while offset < bytes.len() {
        if bytes[offset..].starts_with(b"\x1b[") {
            let possible = &bytes[offset + 2..(offset + 26).min(bytes.len())];
            if let Some(end) = possible
                .iter()
                .position(|byte| !byte.is_ascii_digit() && !b";:".contains(byte))
            {
                if possible[end] == b'm' {
                    offset += end + 3;
                    continue;
                }
            }
        }
        safe.push(bytes[offset]);
        offset += 1;
    }
    safe
}

fn present(bytes: &[u8], marker: &[u8]) -> bool {
    strip_sgr(bytes)
        .windows(marker.len())
        .any(|piece| piece == marker)
}

fn projected(bytes: &[u8]) -> Fixed<Vec<(&'static str, u32)>> {
    let normalized = strip_sgr(bytes);
    let text = String::from_utf8_lossy(&normalized);
    let mut admitted = Vec::new();
    for (start, tag) in text.match_indices("__R14_") {
        let chunk = text[start + tag.len()..]
            .split_once("__")
            .ok_or("projection")?
            .0;
        let (key, value) = chunk.rsplit_once('_').ok_or("projection")?;
        let &(key, cap) = FIELDS
            .iter()
            .find(|(name, _)| *name == key)
            .ok_or("projection")?;
        if value.is_empty()
            || value.len() > 5
            || !value.bytes().all(|byte| byte.is_ascii_digit())
            || admitted.iter().any(|(name, _)| *name == key)
        {
            return Err("projection");
        }
        let value = value
            .parse::<u32>()
            .ok()
            .filter(|value| *value <= cap)
            .ok_or("projection")?;
        admitted.push((key, value));
    }
    Ok(admitted)
}

#[derive(Default)]
struct Tap {
    bytes: Vec<u8>,
    cursor: TerminalStream,
    queried: usize,
    answered: usize,
}

impl Tap {
    fn ingest(&mut self, child: &DevelopmentTerminal, bytes: &[u8]) -> Fixed<()> {
        if self.bytes.len() + bytes.len() > LIMIT {
            return Err("output_limit");
        }
        let (queries, _) = self.cursor.observe(Some(bytes), END);
        self.queried += queries;
        if self.queried > 64 {
            return Err("output_limit");
        }
        for _ in 0..queries {
            child.write(b"\x1b[1;1R").map_err(|_| "cursor_write")?;
            self.answered += 1;
        }
        self.bytes.extend_from_slice(bytes);
        Ok(())
    }

    async fn wait(
        &mut self,
        process: &DevelopmentTerminal,
        sub: &mut TerminalSubscription,
        marker: &[u8],
        seconds: u64,
    ) -> Fixed<()> {
        tokio::time::timeout(Duration::from_secs(seconds), async {
            while !present(&self.bytes, marker) {
                let chunk = sub.receiver.recv().await.ok_or("stream_closed")?;
                self.ingest(process, &chunk)?;
            }
            Ok(())
        })
        .await
        .map_err(|_| "timeout")?
    }
}

fn disposable_root() -> Fixed<PathBuf> {
    let supplied = PathBuf::from(std::env::var_os("ASF_R14_FIXTURE").ok_or("setup")?);
    let temporary = std::env::temp_dir().canonicalize().map_err(|_| "setup")?;
    let resolved = supplied.canonicalize().map_err(|_| "setup")?;
    if resolved.parent() != Some(temporary.as_path()) || !bounded_directory(&supplied) {
        return Err("setup");
    }
    let project = resolved.join("project");
    if !bounded_directory(&project) || project.canonicalize().ok().as_ref() != Some(&project) {
        return Err("setup");
    }
    Ok(project)
}

fn bounded_directory(path: &Path) -> bool {
    std::fs::symlink_metadata(path)
        .is_ok_and(|meta| meta.is_dir() && meta.file_attributes() & 0x400 == 0)
}

async fn observe() -> Fixed<Value> {
    let root = disposable_root()?;
    let script = std::env::var("ASF_R14_PROBE").map_err(|_| "setup")?;
    let mode = std::env::var("ASF_R14_MODE").map_err(|_| "setup")?;
    if script.is_empty()
        || script.len() > 3800
        || script.contains(['\n', '\r', '\0'])
        || !matches!(mode.as_str(), "interactive" | "startup")
        || std::env::var_os(SENTINEL).is_none()
    {
        return Err("setup");
    }
    let files = Arc::new(
        FileService::new(
            "p_00000000000000000000000000000014",
            &root,
            Limits::default(),
        )
        .map_err(|_| "setup")?,
    );
    let id = files.primary_root().id;
    if files.process_root(&id).ok().as_ref() != Some(&root) {
        return Err("root_denied");
    }
    let database = root.parent().ok_or("setup")?.join("r14-ide.sqlite3");
    let ide = IdeManager::new(
        files,
        Arc::new(IdeStore::open(&database).map_err(|_| "setup")?),
        Arc::new(RuntimeBudget::new(8, 8)),
        Arc::new(RuntimeBudget::new(8, 8)),
    );
    let shell = PathBuf::from(std::env::var_os("SystemRoot").ok_or("setup")?)
        .join("System32/WindowsPowerShell/v1.0/powershell.exe");
    let startup = if mode == "startup" {
        format!("{START}; {script}")
    } else {
        START.into()
    };
    let profile: ToolProfile = serde_json::from_value(json!({
        "id": "powershell", "name": "PowerShell", "kind": "shell", "executable": shell,
        "arguments": ["-NoLogo", "-NoProfile", "-NoExit", "-Command", &startup], "languages": [], "enabled": true
    })).map_err(|_| "profile")?;
    ide.approve_profile(profile, true).map_err(|_| "profile")?;
    let began = Instant::now();
    let info = ide
        .start_terminal(&id, "powershell", true, 100, 28)
        .map_err(|_| "launch")?;
    let shell = match ide.terminal(&info.id) {
        Ok(shell) => shell,
        Err(_) => {
            let _ = ide.stop_terminal(&info.id);
            return Err("launch");
        }
    };
    let mut tap = Tap::default();
    let mut subscriber = None;
    let (mut ready_ms, mut measure_ms, mut minimum_exit) = (None, None, None);
    let (mut attempted, mut flushed) = (false, false);
    let phase = async {
        let sub = subscriber.insert(shell.process.subscribe().map_err(|_| "subscribe")?);
        tap.ingest(&shell.process, &sub.snapshot)?;
        tap.wait(&shell.process, sub, READY, 4)
            .await
            .map_err(|reason| {
                if reason == "timeout" {
                    "startup_timeout"
                } else {
                    reason
                }
            })?;
        ready_ms = Some(began.elapsed().as_millis());
        let measuring = Instant::now();
        if mode == "interactive" {
            attempted = true;
            let mut input = script.into_bytes();
            input.extend_from_slice(b"\r\n");
            shell.process.write(&input).map_err(|_| "input_write")?;
            flushed = true;
        }
        let done = tap.wait(&shell.process, sub, END, 10).await;
        measure_ms = Some(measuring.elapsed().as_millis());
        done.map_err(|reason| {
            if reason == "timeout" {
                "operation_timeout"
            } else {
                reason
            }
        })
    }
    .await
    .err();
    let snapshot = shell
        .process
        .subscribe()
        .map_or_else(|_| Vec::new(), |sub| sub.snapshot);
    let live = projected(&tap.bytes);
    let history = if snapshot.len() <= LIMIT {
        projected(&snapshot)
    } else {
        Err("projection")
    };
    let cleaned = Instant::now();
    let stopped = ide.stop_terminal(&info.id).is_ok();
    let pid = shell.process.pid;
    let _ = tokio::time::timeout(Duration::from_secs(2), async {
        while shell.process.exit_code().is_none() {
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
        minimum_exit = shell.process.exit_code();
    })
    .await;
    let reaped = minimum_exit.is_some() && factory_proc::owned_process_absent(pid);
    drop(shell);
    drop(ide);
    let closed = if let Some(mut sub) = subscriber {
        tokio::time::timeout(Duration::from_secs(1), async {
            while sub.receiver.recv().await.is_some() {}
        })
        .await
        .is_ok()
    } else {
        false
    };
    let (live, history, rejected) = match (live, history) {
        (Ok(live), Ok(history)) => (live, history, false),
        _ => (Vec::new(), Vec::new(), true),
    };
    Ok(json!({
        "mode": mode, "parentSentinel": true, "rootAuthorized": true, "started": true,
        "readyMs": ready_ms, "inputAttempted": attempted, "inputFlushed": flushed,
        "operationMs": measure_ms, "failure": phase, "live": live, "snapshot": history,
        "projectionRejected": rejected, "queries": tap.queried, "responses": tap.answered,
        "stopped": stopped, "reaped": reaped, "outputClosed": closed,
        "childExit": minimum_exit, "cleanupMs": cleaned.elapsed().as_millis(),
    }))
}

#[tokio::test]
#[ignore = "selected by the exact D14 driver"]
async fn r14_cmdlet_observation() {
    let row = observe()
        .await
        .unwrap_or_else(|phase| json!({"setupFailure": phase}));
    println!("ASF_R14_OBSERVATION:{row}");
}

#[test]
fn r14_marker_projection_preserves_boundaries() {
    assert_eq!(
        projected(b"[Console]::WriteLine('_'+'_R14_VALUE_'+(6*7)+'__')"),
        Ok(vec![])
    );
    assert_eq!(
        projected(b"\x1b[32m__R14_VA\x1b[mLUE_1__\r\n__R14_END_1__"),
        Ok(vec![("VALUE", 1), ("END", 1)])
    );
    for invalid in [
        b"__R14_VALUE_unapproved__".as_slice(),
        b"__R14_VALUE_3__",
        b"__R14_PATH_1__",
        b"__R14_END_1____R14_END_1__",
    ] {
        assert!(projected(invalid).is_err());
    }
}
