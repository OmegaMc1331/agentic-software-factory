//! Test-only subprocess isolation for fixtures using production Memory discovery.

use super::memory_handoff_observation as observation;
use std::{
    ffi::OsStr,
    io::{Read, Seek, SeekFrom},
    process::{Command, Stdio},
    thread,
    time::{Duration, Instant},
};

const CHILD: &str = "ASF_MEMORY_FIXTURE_CHILD";
const CHILD_LIMIT: Duration = Duration::from_secs(180);
const CAPTURE_LIMIT: u64 = 128 * 1024;
const RUNTIME_ENV: &[&str] = &[
    "PATH",
    "SystemRoot",
    "WINDIR",
    "COMSPEC",
    "PATHEXT",
    "TEMP",
    "TMP",
    "TMPDIR",
    "LD_LIBRARY_PATH",
    "DYLD_FALLBACK_LIBRARY_PATH",
];

pub fn in_fixture_process(fixture_env: &[(&str, &str)]) -> bool {
    let thread = thread::current();
    let test = thread
        .name()
        .expect("ASF_QA_CHECKPOINT:core.fixture.process");
    let args = ["--exact", test, "--show-output", "--test-threads=1"];
    if let Some(marker) = std::env::var_os(CHILD) {
        assert!(
            marker == OsStr::new(test)
                && std::env::args_os()
                    .skip(1)
                    .eq(args.into_iter().map(OsStr::new)),
            "ASF_QA_CHECKPOINT:core.fixture.process"
        );
        return true;
    }
    let observed = test == observation::CASE;

    // Preserve the R9 API fixture's runtime allowlist and Git isolation. Use
    // a private file so the timeout can be enforced without pipe deadlocks.
    let mut output = tempfile::tempfile().expect("ASF_QA_CHECKPOINT:core.fixture.tempdir");
    let mut command =
        Command::new(std::env::current_exe().expect("ASF_QA_CHECKPOINT:core.fixture.process"));
    command
        .args(args)
        .env_clear()
        .env(CHILD, test)
        .env("GIT_CONFIG_NOSYSTEM", "1")
        .env(
            "GIT_CONFIG_GLOBAL",
            if cfg!(windows) { "NUL" } else { "/dev/null" },
        )
        .env("GIT_TERMINAL_PROMPT", "0")
        .envs(
            RUNTIME_ENV
                .iter()
                .filter_map(|name| std::env::var_os(name).map(|value| (*name, value))),
        )
        .envs(fixture_env.iter().copied())
        .stdin(Stdio::null())
        .stdout(
            output
                .try_clone()
                .expect("ASF_QA_CHECKPOINT:core.fixture.capture"),
        )
        .stderr(
            output
                .try_clone()
                .expect("ASF_QA_CHECKPOINT:core.fixture.capture"),
        );
    let mut child = command
        .spawn()
        .expect("ASF_QA_CHECKPOINT:core.fixture.process");
    let started = Instant::now();
    let deadline = started + CHILD_LIMIT;
    let status = loop {
        match child.try_wait() {
            Ok(Some(status)) => break status,
            Ok(None) if Instant::now() < deadline => std::thread::sleep(Duration::from_millis(20)),
            result => {
                let _ = child.kill();
                let reaped = child.wait();
                if observed {
                    observation::emit(
                        "child_supervision",
                        if result.is_err() {
                            "wait_error"
                        } else {
                            "deadline"
                        },
                    );
                    observation::bit("fixture_child_reaped", reaped.is_ok());
                    observation::emit(
                        "fixture_child_exit",
                        reaped.ok().and_then(|status| status.code()).unwrap_or(-1),
                    );
                    observation::elapsed("fixture_child_ms", started.elapsed());
                }
                assert!(result.is_err(), "ASF_QA_CHECKPOINT:core.fixture.timeout");
                panic!("ASF_QA_CHECKPOINT:core.fixture.process");
            }
        }
    };
    if observed {
        observation::emit("child_supervision", "exited");
        observation::bit("fixture_child_reaped", true);
        observation::emit("fixture_child_exit", status.code().unwrap_or(-1));
        observation::elapsed("fixture_child_ms", started.elapsed());
    }
    output
        .seek(SeekFrom::Start(0))
        .expect("ASF_QA_CHECKPOINT:core.fixture.capture");
    let mut bytes = Vec::new();
    output
        .take(CAPTURE_LIMIT + 1)
        .read_to_end(&mut bytes)
        .expect("ASF_QA_CHECKPOINT:core.fixture.capture");
    assert!(
        bytes.len() as u64 <= CAPTURE_LIMIT,
        "ASF_QA_CHECKPOINT:core.fixture.capture"
    );
    let transcript = String::from_utf8_lossy(&bytes);
    for line in transcript.lines() {
        if let Some(detail) = line.strip_prefix(observation::PREFIX) {
            if observed
                && detail.len() <= 95
                && detail
                    .bytes()
                    .all(|b| b.is_ascii_alphanumeric() || b"_=".contains(&b))
            {
                eprintln!("{}{detail}", observation::PREFIX);
            }
        } else if let Some(detail) = line.trim().strip_prefix("ASF_QA_DETAIL:") {
            if detail.starts_with("core.")
                && detail.len() <= 130
                && detail
                    .bytes()
                    .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b"._=".contains(&b))
            {
                eprintln!("ASF_QA_DETAIL:{detail}");
            }
        } else if let Some((_, checkpoint)) = line.split_once("ASF_QA_CHECKPOINT:") {
            let checkpoint = checkpoint.split(':').next().unwrap_or_default();
            if checkpoint.starts_with("core.")
                && checkpoint.len() <= 80
                && checkpoint
                    .bytes()
                    .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b"._".contains(&b))
            {
                eprintln!("ASF_QA_CHECKPOINT:{checkpoint}");
            }
        }
    }
    assert!(
        status.success()
            && transcript
                .lines()
                .filter(|line| *line == "running 1 test")
                .count()
                == 1
            && transcript
                .lines()
                .filter(|line| line.starts_with("test result:"))
                .count()
                == 1
            && transcript
                .lines()
                .any(|line| line.starts_with("test result: ok. 1 passed; 0 failed; 0 ignored;")),
        "ASF_QA_CHECKPOINT:core.fixture.process"
    );
    false
}
