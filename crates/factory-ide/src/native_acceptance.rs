//! Windows-only acceptance fixture. Compiled into the library test binary only.

#[path = "../tests/support/terminal_stream.rs"]
mod terminal_stream;

use crate::{config, IdeError, IdeManager, IdeStore, TerminalLaunch, ToolProfile};
use factory_files::{FileService, Limits};
use factory_proc::{owned_process_absent, Bounds, ProcCommand};
use factory_runtime::{DevelopmentTerminal, RuntimeBudget};
use serde::{Deserialize, Serialize};
use serde_json::json;
use sha2::{Digest, Sha256};
use std::collections::{BTreeMap, BTreeSet};
use std::fs;
use std::io::{self, Read};
use std::os::windows::fs::MetadataExt;
use std::os::windows::io::{FromRawHandle, OwnedHandle};
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::{Duration, Instant};
use terminal_stream::{Progress, TerminalStream};

const SEARCH: &str = "PSModulePath";
const CACHE: &str = "PSModuleAnalysisCachePath";
const SENTINEL: &str = "ASF_R11_POWERSHELL_SYNTHETIC_TOKEN";
const UNRELATED: &str = "ASF_R17_UNRELATED_SYNTHETIC_TOKEN";
const WORKER: &str = "native_acceptance::native_child_worker";
const READY: &[u8] = b"__ASF_P06_PS_READY__";
const DONE: &[u8] = b"__ASF_P06_PS_DONE__";
const PRESENT: &[u8] = b"__ASF_R17_PRESENT__";
const LEAK: &[u8] = b"__ASF_R17_FILTER_LEAK__";
const BOUNDARY: &[u8] = b"__ASF_R17_BOUNDARY_REJECTED__";
const COMMAND_ERROR: &[u8] = b"__ASF_R17_COMMAND_REJECTED__";
const PROOF: &[u8] = b"__ASF_P06_NATIVE__\r\n";
const COMPONENTS: [&str; 2] = [
    "Microsoft.PowerShell.Management",
    "Microsoft.PowerShell.Utility",
];
const CMDLET_ASSEMBLIES: [&str; 2] = [
    "Microsoft.PowerShell.Commands.Management",
    "Microsoft.PowerShell.Commands.Utility",
];
const ENGINE_ASSEMBLIES: [&str; 2] = [
    "System.Management.Automation",
    "Microsoft.PowerShell.ConsoleHost",
];
const COMMON: &str = concat!(
    "if($env:PSModulePath -ine $r17Search -or $env:PSModuleAnalysisCachePath -ine $r17Cache -or ",
    "$PSModuleAutoLoadingPreference -ne 'All' -or $PWD.ProviderPath -ine $r17Root){throw 'boundary'};",
    "if($null -ne [Environment]::GetEnvironmentVariable('ASF_R17_UNRELATED_SYNTHETIC_TOKEN')){",
    "[Console]::WriteLine('__ASF_R17_'+'FILTER_LEAK__');throw 'filter'};"
);
const NEGATIVE: &str = concat!(
    "$r17Direct=[Environment]::GetEnvironmentVariable('ASF_R11_POWERSHELL_SYNTHETIC_TOKEN');",
    "if($null -ne $r17Direct){[Console]::WriteLine('__ASF_R17_'+'FILTER_LEAK__');throw 'filter'};",
    "$r17Provider=Test-Path -LiteralPath 'Env:ASF_R11_POWERSHELL_SYNTHETIC_TOKEN' -ErrorAction Stop;",
    "if($r17Provider){[Console]::WriteLine('__ASF_R17_'+'FILTER_LEAK__');throw 'filter'};",
    "Set-Content -LiteralPath terminal-proof.txt -Value '__ASF_P06_NATIVE__' -Encoding Ascii -ErrorAction Stop;",
    "$r17Read=Get-Content -LiteralPath terminal-proof.txt -Raw -ErrorAction Stop;",
    "if($r17Read -cne ('__ASF_P06_NATIVE__'+[char]13+[char]10)){throw 'contents'};",
    "$r17Binding=R17Binding @('Test-Path','Set-Content','Get-Content');",
    "[Console]::WriteLine(('__ASF_R17_'+'BINDING_')+$r17Binding+'__');",
    "[Console]::WriteLine('__ASF_P06_' + 'PS_DONE__');"
);
const POSITIVE: &str = concat!(
    "[Environment]::SetEnvironmentVariable('ASF_R11_POWERSHELL_SYNTHETIC_TOKEN',[string][char]88);",
    "if($null -eq [Environment]::GetEnvironmentVariable('ASF_R11_POWERSHELL_SYNTHETIC_TOKEN') -or ",
    "-not (Test-Path -LiteralPath 'Env:ASF_R11_POWERSHELL_SYNTHETIC_TOKEN' -ErrorAction Stop)){throw 'positive'};",
    "$r17Binding=R17Binding @('Test-Path');",
    "[Console]::WriteLine(('__ASF_R17_'+'BINDING_')+$r17Binding+'__');",
    "[Console]::WriteLine('__ASF_R17_'+'PRESENT__');"
);

type Check<T> = Result<T, &'static str>;

fn require(ok: bool, failure: &'static str) -> Check<()> {
    if ok {
        Ok(())
    } else {
        Err(failure)
    }
}

fn restricted_command(path: impl Into<std::ffi::OsString>) -> ProcCommand {
    config::environment().into_iter().fold(
        ProcCommand::new(path).clear_environment(),
        |command, (key, value)| command.env(key, value),
    )
}

fn local(path: &Path) -> bool {
    path.is_absolute()
        && plain_path(path).as_bytes().get(1) == Some(&b':')
        && path
            .ancestors()
            .collect::<Vec<_>>()
            .into_iter()
            .rev()
            .all(|entry| {
                entry.as_os_str().is_empty()
                    || fs::symlink_metadata(entry)
                        .is_ok_and(|info| info.file_attributes() & 0x400 == 0)
            })
}

fn plain_path(path: &Path) -> String {
    factory_git::git_path(path).replace('/', "\\")
}

fn same_path(left: &Path, right: &Path) -> bool {
    left.canonicalize()
        .ok()
        .zip(right.canonicalize().ok())
        .is_some_and(|(left, right)| left == right)
}

fn confined(path: &Path, owner: &Path) -> bool {
    local(path)
        && path
            .canonicalize()
            .ok()
            .zip(owner.canonicalize().ok())
            .is_some_and(|(path, owner)| path != owner && path.starts_with(owner))
}

fn missing(path: &Path) -> bool {
    matches!(fs::symlink_metadata(path), Err(error) if error.kind() == io::ErrorKind::NotFound)
}

fn bytes(path: &Path, limit: u64) -> Option<Vec<u8>> {
    if !local(path) || !fs::metadata(path).ok()?.is_file() {
        return None;
    }
    let mut buffer = Vec::new();
    fs::File::open(path)
        .ok()?
        .take(limit + 1)
        .read_to_end(&mut buffer)
        .ok()?;
    (buffer.len() as u64 <= limit).then_some(buffer)
}

fn hash_matches(path: &Path, expected: &str) -> bool {
    bytes(path, 16 * 1024 * 1024)
        .is_some_and(|payload| format!("{:x}", Sha256::digest(payload)) == expected)
}

fn entries_are(directory: &Path, expected: &[&str]) -> bool {
    let Some(entries) = fs::read_dir(directory).ok().and_then(|entries| {
        entries
            .map(|entry| entry.ok()?.file_name().into_string().ok())
            .collect::<Option<BTreeSet<_>>>()
    }) else {
        return false;
    };
    entries.iter().map(String::as_str).collect::<BTreeSet<_>>()
        == expected.iter().copied().collect()
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Provenance {
    shell_digest: String,
    engine_digests: [String; 2],
    assembly_digests: [String; 2],
    store_digests: [String; 5],
}

struct Installation {
    home: PathBuf,
    shell: PathBuf,
    engine: [PathBuf; 2],
    assemblies: [PathBuf; 2],
    search: PathBuf,
    provenance: Provenance,
}

impl Installation {
    fn stage(owner: &Path) -> Check<Self> {
        let system = PathBuf::from(std::env::var_os("SystemRoot").ok_or("SYSTEM_ROOT")?);
        let home = system.join("System32/WindowsPowerShell/v1.0");
        let python = config::resolve_executable(Path::new("python.exe")).map_err(|_| "PYTHON")?;
        let script = Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("tests/support/powershell/verify_fixture.py");
        let result = restricted_command(python)
            .args(["-I", "-B"])
            .arg(script)
            .arg(plain_path(owner))
            .current_dir(owner)
            .run(Bounds::new(Duration::from_secs(8), 2048, 2048))
            .map_err(|_| "TRUST_PROCESS")?;
        require(result.success(), "TRUST_POLICY")?;
        let provenance = serde_json::from_slice(&result.stdout).map_err(|_| "TRUST_RESPONSE")?;
        let gac = system.join("Microsoft.NET/assembly/GAC_MSIL");
        let assembly = |name| {
            gac.join(name)
                .join("v4.0_3.0.0.0__31bf3856ad364e35")
                .join(format!("{name}.dll"))
        };
        Ok(Self {
            shell: home.join("powershell.exe"),
            home,
            engine: ENGINE_ASSEMBLIES.map(assembly),
            assemblies: CMDLET_ASSEMBLIES.map(assembly),
            search: owner.join("module-store"),
            provenance,
        })
    }

    fn current(&self, owner: &Path) -> bool {
        if !confined(&self.search, owner)
            || !entries_are(&self.search, &COMPONENTS)
            || !hash_matches(&self.shell, &self.provenance.shell_digest)
            || !self
                .engine
                .iter()
                .zip(&self.provenance.engine_digests)
                .all(|(path, digest)| hash_matches(path, digest))
            || !self
                .assemblies
                .iter()
                .zip(&self.provenance.assembly_digests)
                .all(|(path, digest)| hash_matches(path, digest))
        {
            return false;
        }
        let mut digests = self.provenance.store_digests.iter();
        COMPONENTS
            .iter()
            .zip(CMDLET_ASSEMBLIES)
            .enumerate()
            .all(|(index, (name, assembly))| {
                let directory = self.search.join(name);
                let manifest = format!("{name}.psd1");
                let dll = format!("{assembly}.dll");
                let utility = format!("{name}.psm1");
                let mut expected = vec![manifest.as_str(), dll.as_str()];
                if index == 1 {
                    expected.push(&utility);
                }
                confined(&directory, owner)
                    && entries_are(&directory, &expected)
                    && expected.iter().all(|file| {
                        digests
                            .next()
                            .is_some_and(|digest| hash_matches(&directory.join(file), digest))
                    })
            })
    }
}

#[derive(Clone)]
pub(super) struct VerifiedFixture {
    owned: PathBuf,
    root: PathBuf,
    cache: PathBuf,
    native: Arc<Installation>,
}

impl VerifiedFixture {
    fn startup(&self) -> String {
        let management = self.native.search.join(COMPONENTS[0]);
        let mut command = String::new();
        for (variable, path) in [
            ("Home", &self.native.home),
            ("Engine", &self.native.engine[0]),
            ("Console", &self.native.engine[1]),
            ("Search", &self.native.search),
            ("Cache", &self.cache),
            ("Root", &self.root),
            (
                "Manifest",
                &management.join(format!("{}.psd1", COMPONENTS[0])),
            ),
            ("ManagementAssembly", &self.native.assemblies[0]),
            (
                "StagedAssembly",
                &management.join(format!("{}.dll", CMDLET_ASSEMBLIES[0])),
            ),
        ] {
            let path = plain_path(path).replace('\'', "''");
            command.push_str(&format!("$r17{variable}='{path}';"));
        }
        command.push_str(include_str!("../tests/support/powershell/r16_cache.ps1"));
        command.push('\n');
        command.push_str(include_str!("../tests/support/powershell/startup.ps1"));
        command
    }

    fn bootstrap(&self) -> PathBuf {
        self.root.with_file_name("bootstrap.ps1")
    }

    fn arguments(&self) -> Vec<String> {
        // The native child verifies the exact source bytes before evaluating
        // them. This keeps the profile within its existing argument bound.
        let path = plain_path(&self.bootstrap()).replace('\'', "''");
        let digest = format!("{:x}", Sha256::digest(self.startup().as_bytes()));
        let command = format!(
            "$r17Source=[IO.File]::ReadAllBytes('{path}');\
             $r17Hash=[Security.Cryptography.SHA256]::Create();\
             try{{$r17Digest=[BitConverter]::ToString($r17Hash.ComputeHash($r17Source)).Replace('-','')}}finally{{$r17Hash.Dispose()}};\
             if($r17Digest -ine '{digest}'){{exit 97}};\
             . ([ScriptBlock]::Create([Text.Encoding]::UTF8.GetString($r17Source)))"
        );
        let mut arguments = vec!["-NoLogo", "-NoProfile", "-NoExit", "-Command"]
            .into_iter()
            .map(str::to_owned)
            .collect::<Vec<_>>();
        arguments.push(command);
        arguments
    }

    pub(super) fn environment(
        &self,
        mut environment: BTreeMap<String, String>,
        profile: &ToolProfile,
        authorized: &Path,
    ) -> crate::Result<BTreeMap<String, String>> {
        if !self.valid_layout()
            || profile.arguments != self.arguments()
            || !same_path(&profile.executable, &self.native.shell)
            || !same_path(authorized, &self.root)
            || bytes(&self.bootstrap(), 32768).as_deref() != Some(self.startup().as_bytes())
            || !self.native.current(&self.owned)
            || [SEARCH, CACHE, SENTINEL, UNRELATED].into_iter().any(|key| {
                environment
                    .keys()
                    .any(|entry| entry.eq_ignore_ascii_case(key))
            })
        {
            return Err(IdeError::Invalid);
        }
        environment.insert(SEARCH.into(), plain_path(&self.native.search));
        environment.insert(CACHE.into(), plain_path(&self.cache));
        Ok(environment)
    }

    fn valid_layout(&self) -> bool {
        confined(&self.root, &self.owned)
            && confined(&self.bootstrap(), &self.owned)
            && self
                .cache
                .parent()
                .is_some_and(|path| confined(path, &self.owned) && path.is_dir())
            && self.cache.file_name().and_then(|name| name.to_str()) == Some("module-cache")
            && missing(&self.cache)
    }
}

#[link(name = "kernel32")]
unsafe extern "system" {
    fn OpenProcess(access: u32, inherit: i32, pid: u32) -> *mut std::ffi::c_void;
    fn QueryFullProcessImageNameW(
        process: *mut std::ffi::c_void,
        flags: u32,
        executable: *mut u16,
        size: *mut u32,
    ) -> i32;
}

fn image_matches(pid: u32, expected: &Path) -> bool {
    use std::os::windows::{ffi::OsStringExt, io::AsRawHandle};
    // Both calls use a limited-query handle to the owned PID. The sized UTF-16
    // buffer is valid for the duration of the call and OwnedHandle closes it.
    let handle = unsafe { OpenProcess(0x1000, 0, pid) };
    if handle.is_null() {
        return false;
    }
    let handle = unsafe { OwnedHandle::from_raw_handle(handle) };
    let mut executable = [0; 32768];
    let mut size = executable.len() as u32;
    let ok = unsafe {
        QueryFullProcessImageNameW(
            handle.as_raw_handle(),
            0,
            executable.as_mut_ptr(),
            &mut size,
        )
    };
    ok != 0
        && (1..=executable.len()).contains(&(size as usize))
        && same_path(
            &PathBuf::from(std::ffi::OsString::from_wide(&executable[..size as usize])),
            expected,
        )
}

#[derive(Default)]
struct Probe {
    stream: TerminalStream,
    queries: usize,
    responses: usize,
    output: Vec<u8>,
}

impl Probe {
    async fn wait(
        &mut self,
        process: &DevelopmentTerminal,
        subscription: &mut factory_runtime::TerminalSubscription,
        marker: &[u8],
        timeout: &'static str,
    ) -> Check<()> {
        let snapshot = std::mem::take(&mut subscription.snapshot);
        tokio::time::timeout(Duration::from_secs(6), async {
            let mut chunk = Some(Arc::<[u8]>::from(snapshot));
            loop {
                let (queries, progress) = self.stream.observe(chunk.as_deref(), marker);
                self.queries += queries;
                require(self.queries <= 4096, "CURSOR_LIMIT")?;
                for _ in 0..queries {
                    process.write(b"\x1b[1;1R").map_err(|_| "CURSOR_WRITE")?;
                    self.responses += 1;
                }
                if let Some(chunk) = &chunk {
                    require(self.output.len() + chunk.len() <= 65536, "OUTPUT_LIMIT")?;
                    self.output.extend_from_slice(chunk);
                }
                for (line, failure) in [
                    (LEAK, "CREDENTIAL_LEAK"),
                    (BOUNDARY, "CHILD_BOUNDARY"),
                    (COMMAND_ERROR, "COMMAND_REJECTED"),
                ] {
                    require(!contains(&self.output, line), failure)?;
                }
                match progress {
                    Progress::Marker => return Ok(()),
                    Progress::Closed => return Err("STREAM_CLOSED"),
                    Progress::Waiting => chunk = subscription.receiver.recv().await,
                }
            }
        })
        .await
        .map_err(|_| timeout)?
    }
}

fn contains(bytes: &[u8], marker: &[u8]) -> bool {
    bytes.windows(marker.len()).any(|part| part == marker)
}

fn runtime_version(bytes: &[u8]) -> Check<String> {
    let prefix = b"__ASF_R17_VERSION_";
    let mut candidates = bytes
        .windows(prefix.len())
        .enumerate()
        .filter(|(_, part)| *part == prefix)
        .map(|(index, _)| &bytes[index + prefix.len()..]);
    let line = candidates.next().ok_or("RUNTIME_IDENTITY")?;
    let end = line
        .windows(2)
        .position(|part| part == b"__")
        .ok_or("RUNTIME_IDENTITY")?;
    let version = std::str::from_utf8(&line[..end]).map_err(|_| "RUNTIME_IDENTITY")?;
    let numbers = version.split('.').collect::<Vec<_>>();
    require(
        candidates.next().is_none()
            && numbers.len() == 4
            && numbers[..2] == ["5", "1"]
            && numbers.iter().all(|number| {
                (1..=6).contains(&number.len())
                    && number.bytes().all(|value| value.is_ascii_digit())
            }),
        "RUNTIME_IDENTITY",
    )?;
    Ok(version.to_owned())
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Observation {
    runtime: String,
    startup_ms: u128,
    command_ms: u128,
    queries: usize,
    responses: usize,
    binding: u8,
    image_matches: bool,
    effective_boundary: bool,
    stopped_and_reaped: bool,
}

async fn run_native(
    ide: &IdeManager,
    root: &str,
    fixture: Arc<VerifiedFixture>,
    positive: bool,
) -> Check<Observation> {
    let started = Instant::now();
    let info = ide
        .start_terminal_inner(
            root,
            "powershell",
            true,
            (100, 28),
            TerminalLaunch::HermeticPowerShell(fixture.clone()),
        )
        .map_err(|_| "NATIVE_START")?;
    let terminal = ide.terminal(&info.id).map_err(|_| "TERMINAL_OWNER")?;
    let process = &terminal.process;
    let mut probe = Probe::default();
    let observed = async {
        require(info.pid == process.pid && image_matches(info.pid, &fixture.native.shell), "PROCESS_IMAGE")?;
        let mut subscriber = process.subscribe().map_err(|_| "SUBSCRIBE")?;
        probe.wait(process, &mut subscriber, READY, "STARTUP_TIMEOUT").await?;
        let runtime = runtime_version(&probe.output)?;
        let startup_ms = started.elapsed().as_millis();
        let action = if positive { POSITIVE } else { NEGATIVE };
        let command = format!(
            "try{{{COMMON}{action}}}catch{{[Console]::WriteLine('__ASF_R17_'+'COMMAND_REJECTED__')}}\r\n"
        );
        let command_start = Instant::now();
        process.write(command.as_bytes()).map_err(|_| "INPUT_WRITE")?;
        let expected = if positive { PRESENT } else { DONE };
        probe.wait(process, &mut subscriber, expected, "COMPLETION_TIMEOUT").await?;
        let command_ms = command_start.elapsed().as_millis();
        let binding = match (
            contains(&probe.output, b"__ASF_R17_BINDING_1__"),
            contains(&probe.output, b"__ASF_R17_BINDING_2__"),
        ) {
            (true, false) => 1,
            (false, true) => 2,
            _ => return Err("MODULE_BINDING"),
        };
        let proof = fixture.root.join("terminal-proof.txt");
        if positive {
            require(missing(&proof), "POSITIVE_WROTE_PROOF")?;
        } else {
            require(confined(&proof, &fixture.root) && bytes(&proof, 64).as_deref() == Some(PROOF), "PROOF_BYTES")?;
        }
        Ok(Observation {
            runtime, startup_ms, command_ms, queries: probe.queries, responses: probe.responses,
            binding, image_matches: true, effective_boundary: true, stopped_and_reaped: true,
        })
    }.await;
    let stopped = ide.stop_terminal(&info.id).is_ok();
    let reaped = tokio::time::timeout(Duration::from_secs(3), async {
        while process.exit_code().is_none() || !owned_process_absent(info.pid) {
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
    })
    .await
    .is_ok();
    require(stopped && reaped, "NATIVE_CLEANUP")?;
    observed
}

fn approve(ide: &IdeManager, fixture: &VerifiedFixture) -> Check<ToolProfile> {
    let profile: ToolProfile = serde_json::from_value(json!({
        "id": "powershell", "name": "PowerShell", "kind": "shell",
        "executable": fixture.native.shell, "arguments": fixture.arguments(), "enabled": true
    }))
    .map_err(|_| "PROFILE_SHAPE")?;
    ide.approve_profile(profile, true)
        .map_err(|_| "PROFILE_APPROVAL")
}

async fn exercise(owned: &Path, native: Arc<Installation>, positive: bool) -> Check<Observation> {
    let case = if positive { "positive" } else { "filtered" };
    let layout = owned.join(case);
    let root = layout.join("project");
    let cache_dir = layout.join("cache");
    fs::create_dir_all(&root).map_err(|_| "FIXTURE_ROOT")?;
    fs::create_dir(&cache_dir).map_err(|_| "FIXTURE_CACHE")?;
    factory_git::Repo::initialize(&root).map_err(|_| "FIXTURE_GIT")?;
    let files = Arc::new(
        FileService::new(
            "p_00000000000000000000000000000017",
            &root,
            Limits::default(),
        )
        .map_err(|_| "FILE_ROOT")?,
    );
    let id = files
        .roots()
        .map_err(|_| "FILE_ROOT")?
        .into_iter()
        .next()
        .ok_or("FILE_ROOT")?
        .id;
    require(
        files
            .process_root(&id)
            .is_ok_and(|path| same_path(&path, &root)),
        "FILE_ROOT",
    )?;
    let store = Arc::new(IdeStore::open(&layout.join("ide.sqlite3")).map_err(|_| "IDE_STORE")?);
    let ide = IdeManager::new(
        files,
        store,
        Arc::new(RuntimeBudget::new(8, 8)),
        Arc::new(RuntimeBudget::new(8, 8)),
    );
    let fixture = Arc::new(VerifiedFixture {
        owned: owned.into(),
        root,
        cache: cache_dir.join("module-cache"),
        native,
    });
    fs::write(fixture.bootstrap(), fixture.startup()).map_err(|_| "FIXTURE_BOOTSTRAP")?;
    require(
        missing(&fixture.root.join("terminal-proof.txt")),
        "FIXTURE_PROOF",
    )?;
    if !positive {
        require(
            matches!(
                ide.start_terminal(&id, "powershell", true, 100, 28),
                Err(IdeError::NotFound | IdeError::Unapproved)
            ),
            "UNAPPROVED_EXECUTABLE",
        )?;
    }
    let profile = approve(&ide, &fixture)?;
    if !positive {
        require(
            matches!(
                ide.start_terminal(&id, "powershell", false, 100, 28),
                Err(IdeError::Unapproved)
            ),
            "UNCONFIRMED_START",
        )?;
        require(
            ide.start_terminal("unregistered-root", "powershell", true, 100, 28)
                .is_err(),
            "UNAUTHORIZED_ROOT",
        )?;
        let environment = config::environment();
        let mut invalid_cache = (*fixture).clone();
        invalid_cache.cache = fixture.root.join("missing-parent/module-cache");
        require(
            !invalid_cache.valid_layout()
                && invalid_cache
                    .environment(environment.clone(), &profile, &fixture.root)
                    .is_err(),
            "INVALID_CACHE_ACCEPTED",
        )?;
        let unverified = fixture.native.search.join("unexpected");
        fs::create_dir(&unverified).map_err(|_| "FIXTURE_UNTRUSTED_CONTROL")?;
        let blocked = fixture
            .environment(environment.clone(), &profile, &fixture.root)
            .is_err();
        fs::remove_dir(&unverified).map_err(|_| "FIXTURE_UNTRUSTED_CONTROL")?;
        require(blocked, "INVALID_MODULE_ACCEPTED")?;
        let unapproved = fixture.root.join("unapproved.exe");
        fs::write(&unapproved, b"synthetic unsigned non-executable")
            .map_err(|_| "UNAPPROVED_CONTROL")?;
        let mut tampered = profile.clone();
        tampered.executable = unapproved;
        ide.store
            .put(&ide.files.project_id, "profiles", "powershell", &tampered)
            .map_err(|_| "UNAPPROVED_CONTROL")?;
        let blocked = matches!(
            ide.start_terminal(&id, "powershell", true, 100, 28),
            Err(IdeError::Executable)
        );
        ide.approve_profile(profile.clone(), true)
            .map_err(|_| "PROFILE_APPROVAL")?;
        require(blocked, "UNAPPROVED_EXECUTABLE")?;
        let augmented = fixture
            .environment(environment.clone(), &profile, &fixture.root)
            .map_err(|_| "FILTERED_FIXTURE")?;
        let added = augmented
            .keys()
            .filter(|key| !environment.contains_key(*key))
            .map(String::as_str)
            .collect::<BTreeSet<_>>();
        require(
            added == BTreeSet::from([SEARCH, CACHE])
                && environment
                    .iter()
                    .all(|(key, value)| augmented.get(key) == Some(value)),
            "ENVIRONMENT_SURFACE",
        )?;
    }
    run_native(&ide, &id, fixture, positive).await
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Receipt {
    native_sha256: String,
    engine_sha256: [String; 2],
    command_assemblies_sha256: [String; 2],
    verified_module_members: usize,
    parent_sentinel: bool,
    filtered_credential: bool,
    positive_detection: bool,
    original_cmdlets_executed: bool,
    exact_proof_bytes: bool,
    filtered: Observation,
    positive: Observation,
    fixture_removed: bool,
}

async fn worker() -> Check<Receipt> {
    require(
        std::env::var_os(SENTINEL).is_some(),
        "PARENT_SENTINEL_MISSING",
    )?;
    require(
        [SEARCH, CACHE, UNRELATED]
            .iter()
            .all(|name| std::env::var_os(name).is_some()),
        "PARENT_CONTAMINATION_MISSING",
    )?;
    let environment = config::environment();
    require(
        [SEARCH, CACHE, SENTINEL, UNRELATED]
            .iter()
            .all(|name| !environment.contains_key(*name)),
        "FILTER_POLICY",
    )?;
    let owned = tempfile::Builder::new()
        .prefix("asf-r17-native-")
        .tempdir()
        .map_err(|_| "FIXTURE_CREATE")?;
    let owned_path = owned
        .path()
        .canonicalize()
        .map_err(|_| "FIXTURE_CANONICAL")?;
    let native = Arc::new(Installation::stage(&owned_path)?);
    let filtered = exercise(&owned_path, native.clone(), false).await;
    require(
        !matches!(filtered, Err("CREDENTIAL_LEAK" | "NATIVE_CLEANUP")),
        filtered
            .as_ref()
            .err()
            .copied()
            .unwrap_or("SECURITY_BOUNDARY"),
    )?;
    let positive = exercise(&owned_path, native.clone(), true).await;
    owned.close().map_err(|_| "FIXTURE_CLEANUP")?;
    require(missing(&owned_path), "FIXTURE_CLEANUP")?;
    Ok(Receipt {
        native_sha256: native.provenance.shell_digest.clone(),
        engine_sha256: native.provenance.engine_digests.clone(),
        command_assemblies_sha256: native.provenance.assembly_digests.clone(),
        verified_module_members: native.provenance.store_digests.len(),
        parent_sentinel: true,
        filtered_credential: true,
        positive_detection: true,
        original_cmdlets_executed: true,
        exact_proof_bytes: true,
        filtered: filtered?,
        positive: positive?,
        fixture_removed: true,
    })
}

#[tokio::test]
#[ignore = "spawned by the acceptance test with an isolated synthetic parent environment"]
async fn native_child_worker() {
    match worker().await {
        Ok(result) => println!(
            "ASF_R17_NATIVE:{}",
            serde_json::to_string(&result).expect("fixed R17 receipt")
        ),
        Err(failure) => panic!("ASF_R17_FAILURE:{failure}"),
    }
}

fn run_worker(contaminated: bool) -> factory_proc::ProcOutput {
    let executable = std::env::current_exe().expect("R17 test binary");
    let command =
        restricted_command(executable).args(["--exact", WORKER, "--ignored", "--nocapture"]);
    let command = if contaminated {
        command
            .env(SENTINEL, "r17-fixture")
            .env(UNRELATED, "r17-fixture")
            .env(SEARCH, "r17-invalid-fixture-search")
            .env(CACHE, "r17-invalid-fixture-cache")
    } else {
        command
    };
    command
        .run(Bounds::new(Duration::from_secs(42), 32768, 32768))
        .expect("R17 bounded owned test")
}

#[test]
fn native_powershell_starts_with_filtered_os_environment() {
    let result = run_worker(true);
    if !result.success() {
        let failure = [
            "PARENT_SENTINEL_MISSING",
            "PARENT_CONTAMINATION_MISSING",
            "FILTER_POLICY",
            "TRUST_PROCESS",
            "TRUST_POLICY",
            "TRUST_RESPONSE",
            "FILTERED_FIXTURE",
            "NATIVE_START",
            "PROCESS_IMAGE",
            "CHILD_BOUNDARY",
            "STARTUP_TIMEOUT",
            "INPUT_WRITE",
            "COMPLETION_TIMEOUT",
            "COMMAND_REJECTED",
            "CREDENTIAL_LEAK",
            "PROOF_BYTES",
            "MODULE_BINDING",
            "NATIVE_CLEANUP",
            "FIXTURE_CLEANUP",
            "UNAPPROVED_EXECUTABLE",
            "UNCONFIRMED_START",
            "UNAUTHORIZED_ROOT",
            "INVALID_CACHE_ACCEPTED",
            "INVALID_MODULE_ACCEPTED",
            "ENVIRONMENT_SURFACE",
            "STREAM_CLOSED",
            "RUNTIME_IDENTITY",
        ]
        .into_iter()
        .find(|value| {
            contains(
                &result.stderr,
                format!("ASF_R17_FAILURE:{value}").as_bytes(),
            ) || contains(
                &result.stdout,
                format!("ASF_R17_FAILURE:{value}").as_bytes(),
            )
        })
        .unwrap_or("WORKER_FAILED");
        let phase = match failure {
            "TRUST_PROCESS" | "TRUST_POLICY" | "TRUST_RESPONSE" | "PROCESS_IMAGE" => "executable",
            "CHILD_BOUNDARY" | "STARTUP_TIMEOUT" | "RUNTIME_IDENTITY" => "ready",
            "INPUT_WRITE" => "command",
            "COMPLETION_TIMEOUT" | "COMMAND_REJECTED" | "CREDENTIAL_LEAK" | "MODULE_BINDING" => {
                "completion"
            }
            "PROOF_BYTES" => "content",
            "NATIVE_CLEANUP" | "FIXTURE_CLEANUP" => "cleanup",
            _ => "start",
        };
        eprintln!("ASF_QA_CHECKPOINT:ide.ps.{phase}");
        panic!("ASF_R17_FAILURE:{failure}");
    }
    let prefix = b"ASF_R17_NATIVE:";
    let mut rows = result
        .stdout
        .split(|byte| *byte == b'\n')
        .filter_map(|line| line.strip_prefix(prefix));
    let receipt: Receipt = serde_json::from_slice(rows.next().expect("R17 receipt missing"))
        .expect("R17 receipt malformed");
    assert!(rows.next().is_none(), "R17 duplicate receipt");
    println!(
        "ASF_R17_NATIVE:{}",
        serde_json::to_string(&receipt).expect("fixed R17 receipt")
    );
}

#[test]
fn missing_parent_sentinel_fails_before_launch() {
    let result = run_worker(false);
    assert!(
        !result.success() && contains(&result.stderr, b"ASF_R17_FAILURE:PARENT_SENTINEL_MISSING")
    );
    assert!(!contains(&result.stdout, b"ASF_R17_NATIVE:"));
}

#[test]
fn marker_and_proof_controls_are_exact() {
    let echo = format!("[Console]::WriteLine('__ASF_P06_' + 'PS_DONE__') {NEGATIVE} {POSITIVE}");
    for marker in [DONE, PRESENT, LEAK] {
        assert!(!contains(echo.as_bytes(), marker));
    }
    assert!(runtime_version(b"__ASF_R17_VERSION_5.1.26100.9818__").is_ok());
    assert!(runtime_version(b"__ASF_R17_VERSION_5.1.path__").is_err());
    assert!(runtime_version(b"__ASF_R17_VERSION_5.1.1.1__ __ASF_R17_VERSION_5.1.1.1__").is_err());
    for wrong in [
        b"__ASF_P06_NATIVE__".as_slice(),
        b"__ASF_P06_NATIVE__\n",
        b" __ASF_P06_NATIVE__\r\n",
    ] {
        assert_ne!(PROOF, wrong);
    }
}
