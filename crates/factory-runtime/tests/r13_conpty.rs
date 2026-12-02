#![cfg(windows)]

use factory_proc::windows_job::JobGuard;
use portable_pty::{native_pty_system, Child, CommandBuilder, MasterPty, PtySize};
use serde_json::{json, Value};
use std::io::{Read, Write};
use std::os::windows::io::{AsRawHandle, BorrowedHandle, FromRawHandle, OwnedHandle};
use std::sync::{mpsc, Arc, Mutex};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};
use windows_sys::Win32::Foundation::{HANDLE, INVALID_HANDLE_VALUE, WAIT_OBJECT_0};
use windows_sys::Win32::System::Threading::{
    CreateProcessW, DeleteProcThreadAttributeList, GetExitCodeProcess,
    InitializeProcThreadAttributeList, TerminateProcess, UpdateProcThreadAttribute,
    WaitForSingleObject, CREATE_UNICODE_ENVIRONMENT, EXTENDED_STARTUPINFO_PRESENT,
    PROCESS_INFORMATION, STARTF_USESTDHANDLES, STARTUPINFOEXW,
};

#[path = "support/r13_terminal.rs"]
mod support;
use support::{
    display_path, exercise, launch_failure, Cleanup, Diagnostic, Launch, Session, COLS,
    DIAGNOSTIC_MARKER, INLINE, LIMIT, R11_STARTUP, READY, ROWS, VALUE,
};

type Reader = Box<dyn Read + Send>;
type Writer = Box<dyn Write + Send>;

enum Pty {
    Portable { _master: Box<dyn MasterPty + Send> },
    Native { _console: NativeConsole },
}

enum Process {
    Portable(Box<dyn Child + Send + Sync>),
    Native(OwnedHandle),
}

impl Process {
    fn handle(&self) -> Diagnostic<BorrowedHandle<'_>> {
        let handle = match self {
            Self::Portable(child) => child.as_raw_handle().ok_or("ownership")?,
            Self::Native(child) => child.as_raw_handle(),
        };
        Ok(unsafe { BorrowedHandle::borrow_raw(handle) })
    }

    fn wait_exit(&self) -> Option<u32> {
        let handle = self.handle().ok()?.as_raw_handle();
        let mut exit = 0;
        (unsafe { WaitForSingleObject(handle, 3_000) } == WAIT_OBJECT_0
            && unsafe { GetExitCodeProcess(handle, &mut exit) } != 0)
            .then_some(exit)
    }
}

struct Reference {
    output: mpsc::Receiver<Diagnostic<Vec<u8>>>,
    history: Arc<Mutex<Vec<u8>>>,
    drain: Option<JoinHandle<bool>>,
    writer: Option<Writer>,
    pty: Option<Pty>,
    child: Process,
    job: JobGuard,
}

impl Reference {
    fn start(pty: Pty, child: Process, mut reader: Reader, writer: Writer) -> Diagnostic<Self> {
        let handle = child.handle()?;
        let Some(job) = JobGuard::assign_borrowed(handle) else {
            unsafe { TerminateProcess(handle.as_raw_handle(), 1) };
            let _ = child.wait_exit();
            return Err("ownership");
        };
        let (send, output) = mpsc::channel();
        let history = Arc::new(Mutex::new(Vec::new()));
        let observed = history.clone();
        let drain = thread::Builder::new()
            .spawn(move || {
                let mut chunk = [0; 4096];
                let mut overflow = false;
                loop {
                    match reader.read(&mut chunk) {
                        Ok(0) => return true,
                        Ok(size) => {
                            if overflow {
                                continue;
                            }
                            let mut history = observed.lock().expect("owned reader history");
                            if history.len() + size > LIMIT {
                                overflow = true;
                                let _ = send.send(Err("output_limit"));
                            } else {
                                history.extend_from_slice(&chunk[..size]);
                                let _ = send.send(Ok(chunk[..size].to_vec()));
                            }
                        }
                        Err(error) if matches!(error.raw_os_error(), Some(109 | 232 | 233)) => {
                            return true
                        }
                        Err(_) => {
                            let _ = send.send(Err("output_read"));
                            return false;
                        }
                    }
                }
            })
            .map_err(|_| "ownership")?;
        Ok(Self {
            output,
            history,
            drain: Some(drain),
            writer: Some(writer),
            pty: Some(pty),
            child,
            job,
        })
    }

    fn portable(launch: &Launch) -> Diagnostic<Self> {
        let pty = native_pty_system()
            .openpty(PtySize {
                cols: COLS,
                rows: ROWS,
                pixel_width: 0,
                pixel_height: 0,
            })
            .map_err(|_| "conpty")?;
        let reader = pty.master.try_clone_reader().map_err(|_| "conpty")?;
        let writer = pty.master.take_writer().map_err(|_| "conpty")?;
        let mut command = CommandBuilder::new(display_path(&launch.shell));
        command.args(&launch.args);
        command.cwd(display_path(&launch.root));
        command.env_clear();
        for (key, value) in &launch.environment {
            command.env(key, value);
        }
        let child = pty.slave.spawn_command(command).map_err(|_| "launch")?;
        drop(pty.slave);
        Self::start(
            Pty::Portable {
                _master: pty.master,
            },
            Process::Portable(child),
            reader,
            writer,
        )
    }
}

impl Session for Reference {
    fn initial(&self) -> Vec<u8> {
        Vec::new()
    }

    fn next(&mut self, timeout: Duration) -> Diagnostic<Vec<u8>> {
        self.output
            .recv_timeout(timeout)
            .map_err(|error| match error {
                mpsc::RecvTimeoutError::Timeout => "deadline",
                mpsc::RecvTimeoutError::Disconnected => "stream_closed",
            })?
    }

    fn send(&mut self, bytes: &[u8]) -> Diagnostic<()> {
        let writer = self.writer.as_mut().ok_or("input_write")?;
        writer
            .write_all(bytes)
            .and_then(|_| writer.flush())
            .map_err(|_| "input_write")
    }

    fn snapshot(&self) -> Vec<u8> {
        self.history.lock().expect("owned reader history").clone()
    }

    fn cleanup(&mut self) -> Cleanup {
        self.job.terminate();
        let exit = self.child.wait_exit();
        let stopped = self.job.wait_empty(Duration::from_secs(2));
        self.writer.take();
        self.pty.take();
        let began = Instant::now();
        while self
            .drain
            .as_ref()
            .is_some_and(|reader| !reader.is_finished())
            && began.elapsed() < Duration::from_secs(2)
        {
            thread::sleep(Duration::from_millis(10));
        }
        let output_closed = self
            .drain
            .take()
            .is_some_and(|reader| reader.is_finished() && reader.join().unwrap_or(false));
        Cleanup {
            stopped,
            reaped: exit.is_some(),
            output_closed,
            exit,
        }
    }
}

#[repr(C)]
struct Coord {
    x: i16,
    y: i16,
}

// These two console calls are the only SDK declarations outside the already
// enabled windows-sys features. No additional binding or build input is needed.
#[link(name = "kernel32")]
unsafe extern "system" {
    fn CreatePseudoConsole(
        size: Coord,
        input: HANDLE,
        output: HANDLE,
        flags: u32,
        console: *mut HANDLE,
    ) -> i32;
    fn ClosePseudoConsole(console: HANDLE);
}

struct NativeConsole(HANDLE);

impl Drop for NativeConsole {
    fn drop(&mut self) {
        unsafe { ClosePseudoConsole(self.0) };
    }
}

struct Attributes(Vec<usize>);

impl Attributes {
    fn new(console: HANDLE) -> Diagnostic<Self> {
        let mut bytes = 0;
        unsafe { InitializeProcThreadAttributeList(std::ptr::null_mut(), 1, 0, &mut bytes) };
        if bytes == 0 || bytes > 65_536 {
            return Err("conpty");
        }
        let mut storage = vec![0; bytes.div_ceil(std::mem::size_of::<usize>())];
        if unsafe {
            InitializeProcThreadAttributeList(storage.as_mut_ptr().cast(), 1, 0, &mut bytes)
        } == 0
        {
            return Err("conpty");
        }
        let mut attrs = Self(storage);
        if unsafe {
            UpdateProcThreadAttribute(
                attrs.0.as_mut_ptr().cast(),
                0,
                0x00020016,
                console,
                std::mem::size_of::<HANDLE>(),
                std::ptr::null_mut(),
                std::ptr::null_mut(),
            )
        } == 0
        {
            return Err("conpty");
        }
        Ok(attrs)
    }
}

impl Drop for Attributes {
    fn drop(&mut self) {
        unsafe { DeleteProcThreadAttributeList(self.0.as_mut_ptr().cast()) };
    }
}

fn wide(text: &str) -> Vec<u16> {
    text.encode_utf16().chain([0]).collect()
}

fn native(launch: &Launch) -> Diagnostic<Reference> {
    let (to_console, writer) = std::io::pipe().map_err(|_| "conpty")?;
    let (reader, from_console) = std::io::pipe().map_err(|_| "conpty")?;
    let mut dc = std::ptr::null_mut();
    // Match the exact flags used by the locked portable-pty Windows backend.
    let flags = 0x1 | 0x2 | 0x4;
    if unsafe {
        CreatePseudoConsole(
            Coord {
                x: COLS as i16,
                y: ROWS as i16,
            },
            to_console.as_raw_handle(),
            from_console.as_raw_handle(),
            flags,
            &mut dc,
        )
    } != 0
        || dc.is_null()
    {
        return Err("conpty");
    }
    let console = NativeConsole(dc);
    // Keep the output reader open until close. On early failure, close the
    // pipe explicitly first so an older Windows build cannot block teardown.
    let child = spawn_native(launch, console.0);
    drop(from_console);
    drop(to_console);
    let child = match child {
        Ok(child) => child,
        Err(phase) => {
            drop(reader);
            return Err(phase);
        }
    };
    Reference::start(
        Pty::Native { _console: console },
        Process::Native(child),
        Box::new(reader),
        Box::new(writer),
    )
}

fn spawn_native(launch: &Launch, console: HANDLE) -> Diagnostic<OwnedHandle> {
    let mut attrs = Attributes::new(console)?;
    let mut start = STARTUPINFOEXW::default();
    start.StartupInfo.cb = std::mem::size_of::<STARTUPINFOEXW>() as u32;
    start.StartupInfo.dwFlags = STARTF_USESTDHANDLES;
    start.StartupInfo.hStdInput = INVALID_HANDLE_VALUE;
    start.StartupInfo.hStdOutput = INVALID_HANDLE_VALUE;
    start.StartupInfo.hStdError = INVALID_HANDLE_VALUE;
    start.lpAttributeList = attrs.0.as_mut_ptr().cast();
    let program = display_path(&launch.shell);
    if program.contains('"')
        || launch
            .args
            .iter()
            .any(|arg| arg.contains(['"', '\\', '\0']))
    {
        return Err("setup");
    }
    let quoted = |arg: &str| format!("\"{arg}\"");
    let text = std::iter::once(program.as_str())
        .chain(launch.args.iter().map(String::as_str))
        .map(quoted)
        .collect::<Vec<_>>()
        .join(" ");
    let mut command = wide(&text);
    let mut environment: Vec<_> = launch.environment.iter().collect();
    environment.sort_by_key(|(key, _)| key.to_ascii_uppercase());
    let mut environment = environment
        .iter()
        .flat_map(|(key, value)| wide(&format!("{key}={value}")))
        .chain([0])
        .collect::<Vec<_>>();
    let exe = wide(&program);
    let cwd = wide(&display_path(&launch.root));
    let mut process = PROCESS_INFORMATION::default();
    if unsafe {
        CreateProcessW(
            exe.as_ptr(),
            command.as_mut_ptr(),
            std::ptr::null(),
            std::ptr::null(),
            0,
            EXTENDED_STARTUPINFO_PRESENT | CREATE_UNICODE_ENVIRONMENT,
            environment.as_mut_ptr().cast(),
            cwd.as_ptr(),
            &start.StartupInfo,
            &mut process,
        )
    } == 0
    {
        return Err("launch");
    }
    let _thread = unsafe { OwnedHandle::from_raw_handle(process.hThread) };
    Ok(unsafe { OwnedHandle::from_raw_handle(process.hProcess) })
}

fn run(case: &str) -> Diagnostic<Value> {
    let launch = Launch::from_fixture(R11_STARTUP)?;
    let began = Instant::now();
    let (mut reference, harness, backend) = match case {
        "portable-inline" => (
            Reference::portable(&launch)?,
            "portable",
            support::portable_backend(),
        ),
        "native-inline" => (native(&launch)?, "native", "system"),
        _ => return Err("setup"),
    };
    let row = exercise(&mut reference, began, READY, Some(INLINE), &[VALUE]);
    let result = if row.flushed && (row.live || row.snapshot) {
        "EVALUATED"
    } else {
        "UNKNOWN"
    };
    Ok(json!({
        "case": case, "harness": harness, "configuration": launch.identity("r11_startup_inline", backend),
        "session": row.evidence(), "result": result, "credential": "NOT_RUN",
        "startup": {}, "startupIdentityRejected": false, "fileProof": "NOT_RUN",
    }))
}

#[test]
#[ignore = "selected and projected by the D13 diagnostic driver"]
fn r13_reference_observation() {
    let case = std::env::var("ASF_R13_CASE")
        .ok()
        .filter(|value| ["portable-inline", "native-inline"].contains(&value.as_str()))
        .unwrap_or_else(|| "invalid".into());
    let row = run(&case).unwrap_or_else(|phase| launch_failure(&case, phase));
    println!("{DIAGNOSTIC_MARKER}{row}");
}
