#![cfg(windows)]

use factory_files::{FileService, Limits};
use factory_ide::{IdeManager, IdeStore, ToolProfile};
use factory_runtime::{DevelopmentTerminal, RuntimeBudget, TerminalSubscription};
use serde::Deserialize;
use serde_json::{json, Value};
use std::io::Read;
use std::os::windows::fs::MetadataExt;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::Arc;
use std::time::{Duration, Instant};

#[path = "support/terminal_stream.rs"]
mod terminal_stream;
use terminal_stream::TerminalStream;

const READY: &[u8] = b"__R16_READY_1__";
const END: &[u8] = b"__R16_END_1__";
const ORIGINAL_DONE: &[u8] = b"__ASF_P06_PS_DONE__";
const LIMIT: usize = 128 * 1024;
const SENTINEL: &str = "ASF_R11_POWERSHELL_SYNTHETIC_TOKEN";
type Fixed<T> = Result<T, &'static str>;

const FIELDS: &[(&str, u32)] = &[
    ("READY", 1),
    ("BOUNDARY", 1),
    ("LAUNCH", 2),
    ("CHILD", u32::MAX),
    ("MODULE_ID", 2),
    ("EFFECTIVE", 1),
    ("VARIANT", 4),
    ("OVERRIDE", 1),
    ("CACHE_MATCH", 1),
    ("CACHE_PARENT", 1),
    ("CACHE_INITIAL", 1),
    ("PRE_OPERATION_CACHE", 1),
    ("LOADED", 1),
    ("ENTRY", 1),
    ("BEFORE", 1),
    ("RETURN", 1),
    ("VALUE", 2),
    ("ERROR", 5),
    ("END", 1),
    ("INJECTED", 1),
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
    for (start, tag) in text.match_indices("__R16_") {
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
            || value.len() > 10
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

fn disposable_root(supplied: &Path) -> Fixed<PathBuf> {
    let temporary = std::env::temp_dir().canonicalize().map_err(|_| "setup")?;
    let resolved = supplied.canonicalize().map_err(|_| "setup")?;
    if resolved.parent() != Some(temporary.as_path()) || !bounded_directory(supplied) {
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

fn missing(path: &Path) -> bool {
    matches!(path.symlink_metadata(), Err(error) if error.kind() == std::io::ErrorKind::NotFound)
}

#[link(name = "shell32")]
unsafe extern "system" {
    fn SHGetFolderPathW(hwnd: usize, csidl: i32, token: usize, flags: u32, path: *mut u16) -> i32;
}

fn known_folder_matches(local: &Path) -> bool {
    use std::os::windows::ffi::OsStringExt;
    let mut buffer = [0; 260];
    // CSIDL_LOCAL_APPDATA, with no create flag. This reads the folder identity.
    if unsafe { SHGetFolderPathW(0, 28, 0, 0, buffer.as_mut_ptr()) } != 0 {
        return false;
    }
    let Some(end) = buffer.iter().position(|character| *character == 0) else {
        return false;
    };
    let folder = PathBuf::from(std::ffi::OsString::from_wide(&buffer[..end]));
    !folder.as_os_str().is_empty()
        && factory_git::git_path(&folder).eq_ignore_ascii_case(&factory_git::git_path(local))
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Launch {
    startup: String,
    search: PathBuf,
    cache: Option<PathBuf>,
    variant: String,
}

fn launch() -> Fixed<()> {
    // IdeManager applies the production environment filter to this process.
    // The launcher adds only the two diagnostic module settings to the child.
    if std::env::var_os(SENTINEL).is_some() {
        return Err("filter");
    }
    let project = std::env::current_dir()
        .and_then(|path| path.canonicalize())
        .map_err(|_| "launch")?;
    let area = project.parent().ok_or("launch")?;
    if disposable_root(area)? != project {
        return Err("launch");
    }
    let descriptor = project.join("r16-launch.json");
    let metadata = std::fs::symlink_metadata(&descriptor).map_err(|_| "launch")?;
    if !metadata.is_file() || metadata.file_attributes() & 0x400 != 0 || metadata.len() > 16384 {
        return Err("launch");
    }
    let mut raw = Vec::new();
    std::fs::File::open(descriptor)
        .and_then(|file| file.take(16385).read_to_end(&mut raw))
        .map_err(|_| "launch")?;
    if raw.len() > 16384 {
        return Err("launch");
    }
    let plan: Launch = serde_json::from_slice(&raw).map_err(|_| "launch")?;
    let temp = area.parent().ok_or("launch")?;
    let search = plan.search.canonicalize().map_err(|_| "launch")?;
    let local = area.join("localapp");
    let default_cache = local.join("Microsoft/Windows/PowerShell/ModuleAnalysisCache");
    let explicit = local.join("analysis-cache");
    let expected = match plan.variant.as_str() {
        "A" => Some(&explicit),
        "B" => Some(&default_cache),
        "C" | "DEFERRED" => None,
        _ => return Err("launch"),
    };
    let alternate = match plan.variant.as_str() {
        "A" => &default_cache,
        _ => &explicit,
    };
    if search.parent() != Some(temp)
        || !bounded_directory(&plan.search)
        || search.file_name().and_then(|name| name.to_str()) != Some("module-store")
        || [
            "",
            "Microsoft",
            "Microsoft/Windows",
            "Microsoft/Windows/PowerShell",
        ]
        .into_iter()
        .any(|relative| !bounded_directory(&local.join(relative)))
        || plan.cache.as_deref().map(factory_git::git_path)
            != expected.map(|path| factory_git::git_path(path))
        || !missing(expected.unwrap_or(&default_cache))
        || !missing(alternate)
        || (expected.is_none() && !known_folder_matches(&local))
        || plan.startup.len() > 14000
    {
        return Err("launch");
    }
    let shell = PathBuf::from(std::env::var_os("SystemRoot").ok_or("launch")?)
        .join("System32/WindowsPowerShell/v1.0/powershell.exe");
    let mut command = Command::new(shell);
    command
        .args([
            "-NoLogo",
            "-NoProfile",
            "-NoExit",
            "-Command",
            &plan.startup,
        ])
        .env("PSModulePath", plan.search);
    if let Some(path) = plan.cache {
        command.env("PSModuleAnalysisCachePath", path);
    } else {
        // The driver separately authorizes implicit launch after observing the
        // signed engine's resolver and its confined Windows known folder.
        command.env_remove("PSModuleAnalysisCachePath");
    }
    let mut child = command.spawn().map_err(|_| "launch")?;
    println!("__R16_LAUNCH_1____R16_CHILD_{}__", child.id());
    child.wait().map_err(|_| "launch")?;
    Ok(())
}

#[test]
#[ignore = "selected only as the source-bound D16 terminal launcher"]
fn r16_launch_owned_powershell() {
    if let Err(failure) = launch() {
        println!("__R16_LAUNCH_{}__", if failure == "filter" { 2 } else { 0 });
    }
}

async fn observe() -> Fixed<Value> {
    let supplied = PathBuf::from(std::env::var_os("ASF_R16_FIXTURE").ok_or("setup")?);
    let root = disposable_root(&supplied)?;
    let script = std::env::var("ASF_R16_PROBE").map_err(|_| "setup")?;
    let mode = "interactive";
    if script.is_empty()
        || script.len() > 3800
        || script.contains(['\n', '\r', '\0'])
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
    let database = root.parent().ok_or("setup")?.join("r16-ide.sqlite3");
    let ide = IdeManager::new(
        files,
        Arc::new(IdeStore::open(&database).map_err(|_| "setup")?),
        Arc::new(RuntimeBudget::new(8, 8)),
        Arc::new(RuntimeBudget::new(8, 8)),
    );
    let launcher = std::env::current_exe().map_err(|_| "setup")?;
    let profile: ToolProfile = serde_json::from_value(json!({
        "id": "powershell", "name": "PowerShell", "kind": "shell", "executable": launcher,
        "arguments": ["--exact", "--ignored", "--nocapture", "r16_launch_owned_powershell"], "languages": [], "enabled": true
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
        attempted = true;
        let mut input = script.into_bytes();
        input.extend_from_slice(b"\r\n");
        shell.process.write(&input).map_err(|_| "input_write")?;
        flushed = true;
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
    let child_id = [live.as_ref().ok(), history.as_ref().ok()]
        .into_iter()
        .flatten()
        .flat_map(|values| values.iter())
        .find_map(|(name, id)| (*name == "CHILD" && *id > 0).then_some(*id));
    let descendant_reaped = if let Some(id) = child_id {
        tokio::time::timeout(Duration::from_secs(2), async {
            while !factory_proc::owned_process_absent(id) {
                tokio::time::sleep(Duration::from_millis(10)).await;
            }
        })
        .await
        .is_ok()
    } else {
        false
    };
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
        (Ok(mut live), Ok(mut history)) => {
            live.retain(|(field, _)| *field != "CHILD");
            history.retain(|(field, _)| *field != "CHILD");
            (live, history, false)
        }
        _ => (Vec::new(), Vec::new(), true),
    };
    Ok(json!({
        "mode": mode, "parentSentinel": true, "rootAuthorized": true, "started": true,
        "readyMs": ready_ms, "inputAttempted": attempted, "inputFlushed": flushed,
        "operationMs": measure_ms, "failure": phase, "live": live, "snapshot": history,
        "projectionRejected": rejected, "queries": tap.queried, "responses": tap.answered,
        "stopped": stopped, "reaped": reaped, "outputClosed": closed,
        "childExit": minimum_exit, "cleanupMs": cleaned.elapsed().as_millis(),
        "descendantObserved": child_id.is_some(), "descendantReaped": descendant_reaped,
        "originalDone": present(&tap.bytes, ORIGINAL_DONE) || present(&snapshot, ORIGINAL_DONE),
    }))
}

#[tokio::test]
#[ignore = "selected by the exact D16 driver"]
async fn r16_cmdlet_observation() {
    let row = observe()
        .await
        .unwrap_or_else(|phase| json!({"setupFailure": phase}));
    println!("ASF_R16_OBSERVATION:{row}");
}

#[test]
fn r16_marker_projection_preserves_boundaries() {
    assert_eq!(
        projected(b"[Console]::WriteLine('_'+'_R16_VALUE_'+(6*7)+'__')"),
        Ok(vec![])
    );
    assert_eq!(
        projected(b"\x1b[32m__R16_VA\x1b[mLUE_1__\r\n__R16_END_1__"),
        Ok(vec![("VALUE", 1), ("END", 1)])
    );
    for invalid in [
        b"__R16_VALUE_unapproved__".as_slice(),
        b"__R16_VALUE_3__",
        b"__R16_PATH_1__",
        b"__R16_END_1____R16_END_1__",
    ] {
        assert!(projected(invalid).is_err());
    }
}
