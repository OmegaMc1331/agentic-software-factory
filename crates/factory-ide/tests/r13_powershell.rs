#![cfg(windows)]

use factory_files::{FileService, Limits};
use factory_ide::{IdeManager, IdeStore, Terminal, ToolProfile};
use factory_runtime::{RuntimeBudget, TerminalSubscription};
use serde_json::{json, Map, Value};
use std::io::{Read, Write};
use std::path::Path;
use std::sync::Arc;
use std::time::{Duration, Instant};

#[path = "../../factory-runtime/tests/support/r13_terminal.rs"]
mod support;
use support::{
    display_path, exercise, has_any, launch_failure, without_sgr, Cleanup, Diagnostic, Launch,
    Session, COLS, DIAGNOSTIC_MARKER, INLINE, R11_STARTUP, READY, ROWS, VALUE,
};

const CREDENTIALS: &[&str] = &[
    "__R13_CRED_ABSENT__",
    "__R13_CRED_PRESENT__",
    "__R13_CRED_UNAVAILABLE__",
];
const CREDENTIAL_CODE: &str = concat!(
    "try { if (Test-Path Env:ASF_R11_POWERSHELL_SYNTHETIC_TOKEN -ErrorAction Stop) { ",
    "[Console]::WriteLine('__R13_CRED_'+'PRESENT__') } else { ",
    "[Console]::WriteLine('__R13_CRED_'+'ABSENT__') } } catch { ",
    "[Console]::WriteLine('__R13_CRED_'+'UNAVAILABLE__') }"
);
const OK: &str = "__R13_OP_OK__";
const NOT_OK: &str = "__R13_OP_FAILED__";
const ROOT_DENIED: &str = "__R13_OP_ROOT_DENIED__";
const STARTUP_END: &str = "__R13_STARTUP_END__";
const PROOF: &str = "r13-inline-proof";
const FIXTURE_ID: &str = "p_00000000000000000000000000000013";

struct Plan {
    startup: String,
    input: Option<String>,
    recipe: &'static str,
    expected: &'static [&'static str],
    proof: Option<(&'static str, &'static str)>,
}

impl Plan {
    fn select(case: &str, root: &Path) -> Diagnostic<Self> {
        let mut plan = Self {
            startup: R11_STARTUP.into(),
            input: Some(INLINE.into()),
            recipe: "r11_startup_inline",
            expected: &[VALUE],
            proof: None,
        };
        match case {
            "asf-inline" => {}
            "startup" => {
                let source = include_str!("support/r13_startup.ps1")
                    .replace("__FIXTURE_ROOT__", &ps_path(root));
                plan.startup = bootstrap(root, &source)?;
                plan.input = None;
                plan.recipe = "startup_independent";
                plan.expected = &[STARTUP_END];
                plan.proof = Some(("r13-startup-health.txt", "r13-startup-health"));
            }
            "startup-positive" => {
                plan.startup = format!(
                    "{R11_STARTUP}; $env:{}=[string][char]88; {CREDENTIAL_CODE}",
                    support::SENTINEL
                );
                plan.input = None;
                plan.recipe = "startup_synthetic_positive";
                plan.expected = CREDENTIALS;
            }
            "asf-d12-bootstrap" => {
                let source = include_str!("support/r13_d12_bootstrap.ps1")
                    .replace("__FIXTURE_ROOT__", &ps_path(root))
                    .replace("__BASIC_EDITOR__", "$false")
                    .replace("__POSITIVE_CONTROL__", "$false");
                plan.startup = bootstrap(root, &source)?;
                plan.recipe = "d12_bootstrap_inline";
            }
            "asf-function" => {
                plan.startup = format!(
                    "function R13Called {{ {} }}; {R11_STARTUP}",
                    INLINE.trim_end()
                );
                plan.input = Some("R13Called\r\n".into());
                plan.recipe = "simple_function";
            }
            "asf-credential" => {
                plan.input = Some(format!("{CREDENTIAL_CODE}\r\n"));
                plan.expected = CREDENTIALS;
                plan.recipe = "inline_credential";
            }
            "asf-root" => {
                plan.input = Some(format!(
                    "if ($PWD.Provider.Name -eq 'FileSystem' -and [String]::Equals($PWD.ProviderPath, '{}', [StringComparison]::OrdinalIgnoreCase)) {{ [Console]::WriteLine('__R13_OP_'+'OK__') }} else {{ [Console]::WriteLine('__R13_OP_'+'ROOT_DENIED__') }}\r\n",
                    ps_path(root)
                ));
                plan.expected = &[OK, ROOT_DENIED];
                plan.recipe = "inline_root";
            }
            "asf-write" | "asf-read" | "asf-journal" => {
                let (recipe, operation) = match case {
                    "asf-write" => {
                        plan.proof = Some(("r13-write.txt", PROOF));
                        ("inline_write", format!("Set-Content -LiteralPath 'r13-write.txt' -Value '{PROOF}' -NoNewline -Encoding Ascii -ErrorAction Stop"))
                    }
                    "asf-read" => {
                        // The read uses its own synthetic input, independent of the write probe.
                        create_file(root, "r13-read.txt", PROOF)?;
                        ("inline_read", format!("if ((Get-Content -LiteralPath 'r13-read.txt' -Raw -ErrorAction Stop) -cne '{PROOF}') {{ throw [InvalidOperationException]::new() }}"))
                    }
                    _ => {
                        plan.proof = Some(("r13-journal.txt", PROOF));
                        ("inline_journal", format!("[IO.File]::AppendAllText([IO.Path]::Combine($PWD.ProviderPath,'r13-journal.txt'),'{PROOF}')"))
                    }
                };
                plan.input = Some(format!("try {{ {operation}; [Console]::WriteLine('__R13_OP_'+'OK__') }} catch {{ [Console]::WriteLine('__R13_OP_'+'FAILED__') }}\r\n"));
                plan.recipe = recipe;
                plan.expected = &[OK, NOT_OK];
            }
            _ => return Err("setup"),
        }
        Ok(plan)
    }

    fn ready(&self) -> &'static str {
        if self.recipe == "d12_bootstrap_inline" {
            "__R12_READY__"
        } else {
            READY
        }
    }
}

fn ps_path(root: &Path) -> String {
    display_path(root).replace('\'', "''")
}

fn create_file(root: &Path, name: &str, text: &str) -> Diagnostic<()> {
    std::fs::OpenOptions::new()
        .create_new(true)
        .write(true)
        .open(root.join(name))
        .and_then(|mut file| file.write_all(text.as_bytes()))
        .map_err(|_| "setup")
}

fn bootstrap(root: &Path, source: &str) -> Diagnostic<String> {
    create_file(root, "r13-startup.txt", source)?;
    Ok(format!(
        ". ([ScriptBlock]::Create([IO.File]::ReadAllText('{}')))",
        ps_path(&root.join("r13-startup.txt"))
    ))
}

struct IdeSession {
    ide: Option<IdeManager>,
    terminal: Option<Arc<Terminal>>,
    id: String,
    sub: TerminalSubscription,
    rt: tokio::runtime::Runtime,
}

impl IdeSession {
    fn start(launch: &Launch) -> Diagnostic<Self> {
        let files = Arc::new(
            FileService::new(FIXTURE_ID, &launch.root, Limits::default()).map_err(|_| "setup")?,
        );
        // The primary IDE root needs no repository, remote or Git configuration.
        let root = files.primary_root().id;
        if files.process_root(&root).ok().as_ref() != Some(&launch.root) {
            return Err("root_denied");
        }
        let state = launch.root.parent().ok_or("setup")?.join("r13-ide.sqlite3");
        let ide = IdeManager::new(
            files,
            Arc::new(IdeStore::open(&state).map_err(|_| "setup")?),
            Arc::new(RuntimeBudget::new(8, 8)),
            Arc::new(RuntimeBudget::new(8, 8)),
        );
        let profile: ToolProfile = serde_json::from_value(json!({
            "id": "powershell", "name": "PowerShell", "kind": "shell", "executable": launch.shell,
            "arguments": launch.args, "languages": [], "enabled": true
        }))
        .map_err(|_| "profile")?;
        ide.approve_profile(profile, true).map_err(|_| "profile")?;
        let rt = tokio::runtime::Builder::new_current_thread()
            .enable_time()
            .build()
            .map_err(|_| "setup")?;
        let info = ide
            .start_terminal(&root, "powershell", true, COLS, ROWS)
            .map_err(|_| "launch")?;
        let terminal = ide.terminal(&info.id).map_err(|_| "launch")?;
        let sub = terminal.process.subscribe().map_err(|_| "subscribe")?;
        Ok(Self {
            ide: Some(ide),
            terminal: Some(terminal),
            id: info.id,
            sub,
            rt,
        })
    }
}

impl Session for IdeSession {
    fn initial(&self) -> Vec<u8> {
        self.sub.snapshot.clone()
    }

    fn next(&mut self, timeout: Duration) -> Diagnostic<Vec<u8>> {
        self.rt.block_on(async {
            tokio::time::timeout(timeout, self.sub.receiver.recv())
                .await
                .map_err(|_| "deadline")?
                .map(|bytes| bytes.to_vec())
                .ok_or("stream_closed")
        })
    }

    fn send(&mut self, bytes: &[u8]) -> Diagnostic<()> {
        self.terminal
            .as_ref()
            .ok_or("input_write")?
            .process
            .write(bytes)
            .map_err(|_| "input_write")
    }

    fn snapshot(&self) -> Vec<u8> {
        self.terminal
            .as_ref()
            .and_then(|term| term.process.subscribe().ok())
            .map_or_else(Vec::new, |sub| sub.snapshot)
    }

    fn cleanup(&mut self) -> Cleanup {
        let Some(term) = self.terminal.take() else {
            return Cleanup::default();
        };
        let ide = self.ide.take().expect("owned terminal manager");
        let stopped = ide.stop_terminal(&self.id).is_ok();
        let begin = Instant::now();
        while term.process.exit_code().is_none() && begin.elapsed() < Duration::from_secs(3) {
            std::thread::sleep(Duration::from_millis(10));
        }
        let exit = term.process.exit_code();
        let reaped = exit.is_some() && factory_proc::owned_process_absent(term.process.pid);
        drop(term);
        drop(ide);
        let output_closed = self.rt.block_on(async {
            tokio::time::timeout(Duration::from_secs(3), async {
                while self.sub.receiver.recv().await.is_some() {}
            })
            .await
            .is_ok()
        });
        Cleanup {
            stopped,
            reaped,
            output_closed,
            exit,
        }
    }
}

fn field(name: &str, value: &str) -> Option<Value> {
    let version = || {
        let parts: Vec<_> = value.split('.').collect();
        ((2..=4).contains(&parts.len())
            && parts.iter().all(|part| {
                !part.is_empty()
                    && part.len() <= 5
                    && part.bytes().all(|byte| byte.is_ascii_digit())
            }))
        .then(|| json!(value))
    };
    match (name, value) {
        (_, "unavailable") => Some(json!("unavailable")),
        ("version" | "loaded" | "available", _) if value != "none" => version(),
        ("loaded" | "available", "none")
        | ("edition", "desktop" | "core" | "other")
        | ("host", "console" | "other")
        | ("root", "authorized" | "denied")
        | ("journal_write", "ok" | "failed")
        | ("journal_read", "ok" | "failed" | "unexpected") => Some(json!(value)),
        ("bitness", "32" | "64")
        | ("stdin" | "stdout", "0" | "1")
        | ("input_mode" | "output_mode", _) => {
            value.parse::<u16>().ok().map(|number| json!(number))
        }
        _ => None,
    }
}

fn startup_fields(bytes: &[u8]) -> Diagnostic<Map<String, Value>> {
    let mut fields = Map::new();
    let normalized = without_sgr(bytes);
    for window in normalized.split(|byte| *byte == b'\r' || *byte == b'\n') {
        let line = String::from_utf8_lossy(window);
        for (start, tag) in line.match_indices("__R13_ID_") {
            let Some((payload, _)) = line[start + tag.len()..].split_once("__") else {
                return Err("observation");
            };
            let Some((name, value)) = payload.split_once('=') else {
                return Err("observation");
            };
            if ![
                "version",
                "edition",
                "bitness",
                "host",
                "stdin",
                "stdout",
                "loaded",
                "available",
                "input_mode",
                "output_mode",
                "root",
                "journal_write",
                "journal_read",
            ]
            .contains(&name)
            {
                return Err("observation");
            }
            if fields
                .insert(name.into(), field(name, value).ok_or("observation")?)
                .is_some()
            {
                return Err("observation");
            }
        }
    }
    Ok(fields)
}

fn file_proof(root: &Path, expected: Option<(&str, &str)>) -> &'static str {
    let Some((name, value)) = expected else {
        return "NOT_RUN";
    };
    let mut bytes = Vec::new();
    let file = std::fs::File::open(root.join(name));
    match file.and_then(|file| file.take(65).read_to_end(&mut bytes)) {
        Ok(_) if bytes == value.as_bytes() => "EXACT",
        Ok(_) => "UNEXPECTED",
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => "MISSING",
        Err(_) => "UNREADABLE",
    }
}

fn run(case: &str) -> Diagnostic<Value> {
    let initial = Launch::from_fixture(R11_STARTUP)?;
    let plan = Plan::select(case, &initial.root)?;
    let launch = Launch::from_fixture(&plan.startup)?;
    let began = Instant::now();
    let mut terminal = IdeSession::start(&launch)?;
    let obs = exercise(
        &mut terminal,
        began,
        plan.ready(),
        plan.input.as_deref(),
        plan.expected,
    );
    let seen =
        |marker| has_any(&obs.output, &[marker]) || has_any(&obs.independent_snapshot, &[marker]);
    let result = if seen(VALUE) && obs.flushed {
        "EVALUATED"
    } else if seen(OK) && obs.flushed {
        "OP_OK"
    } else if seen(NOT_OK) && obs.flushed {
        "OP_FAILED"
    } else if seen(ROOT_DENIED) && obs.flushed {
        "ROOT_DENIED"
    } else if case == "startup" && seen(STARTUP_END) {
        "STARTUP_OBSERVED"
    } else {
        "UNKNOWN"
    };
    let credential = if matches!(case, "startup" | "startup-positive" | "asf-credential") {
        let found: Vec<_> = CREDENTIALS
            .iter()
            .zip(["ABSENT", "PRESENT", "UNAVAILABLE"])
            .filter_map(|(marker, value)| seen(marker).then_some(value))
            .collect();
        match found.as_slice() {
            [value] => *value,
            [] if case == "asf-credential" && !obs.attempted => "NOT_RUN",
            [] => "UNAVAILABLE",
            _ => return Err("observation"),
        }
    } else {
        "NOT_RUN"
    };
    let (startup, rejected) = if case == "startup" {
        match startup_fields(&obs.output) {
            Ok(fields) => (fields, false),
            Err(_) => (Map::new(), true),
        }
    } else {
        (Map::new(), false)
    };
    Ok(json!({
        "case": case, "harness": "asf", "configuration": launch.identity(plan.recipe, support::portable_backend()),
        "session": obs.evidence(), "result": result, "credential": credential,
        "startup": startup, "startupIdentityRejected": rejected, "fileProof": file_proof(&launch.root, plan.proof),
    }))
}

#[test]
#[ignore = "selected and projected by the D13 diagnostic driver"]
fn r13_asf_observation() {
    let case = std::env::var("ASF_R13_CASE")
        .ok()
        .filter(|value| {
            [
                "startup",
                "startup-positive",
                "asf-inline",
                "asf-credential",
                "asf-d12-bootstrap",
                "asf-function",
                "asf-root",
                "asf-write",
                "asf-read",
                "asf-journal",
            ]
            .contains(&value.as_str())
        })
        .unwrap_or_else(|| "invalid".into());
    let row = run(&case).unwrap_or_else(|phase| launch_failure(&case, phase));
    println!("{DIAGNOSTIC_MARKER}{row}");
}

#[test]
fn r13_startup_projection_rejects_unrestricted_values() {
    assert!(startup_fields(b"__R13_ID_version=5.1.1.1__\r\n__R13_ID_loaded=none__").is_ok());
    assert!(startup_fields(b"__R13_ID_version=synthetic-secret__").is_err());
    assert!(startup_fields(b"__R13_ID_unapproved=0__").is_err());
    assert!(startup_fields(b"__R13_ID_version=5.1__\r\n__R13_ID_version=5.1__").is_err());
}
