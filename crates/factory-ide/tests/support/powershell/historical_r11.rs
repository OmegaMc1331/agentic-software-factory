#[cfg(windows)]
#[tokio::test]
async fn native_powershell_starts_with_filtered_os_environment() {
    fn detail(name: &str, value: impl std::fmt::Display) {
        eprintln!("ASF_QA_DETAIL:ide.ps.{name}={value}");
    }

    let f = Fixture::new();
    detail("fixture", 1);
    let executable =
        PathBuf::from(std::env::var_os("SystemRoot").expect("ASF_QA_CHECKPOINT:ide.ps.executable"))
            .join("System32/WindowsPowerShell/v1.0/powershell.exe");
    assert!(executable.is_file(), "ASF_QA_CHECKPOINT:ide.ps.executable");
    detail("executable", 1);
    // Split markers in command text so the console cannot satisfy the probe by echoing input.
    let profile: ToolProfile = serde_json::from_value(json!({
        "id": "powershell", "name": "PowerShell", "kind": "shell", "executable": executable,
        "arguments": ["-NoLogo", "-NoProfile", "-NoExit", "-Command",
            "[Console]::WriteLine('__ASF_P06_' + 'PS_READY__')"],
        "languages": [], "enabled": true
    }))
    .expect("ASF_QA_CHECKPOINT:ide.ps.profile");
    f.ide
        .approve_profile(profile, true)
        .unwrap_or_else(|_| panic!("ASF_QA_CHECKPOINT:ide.ps.profile"));
    detail("profile", 1);
    let authorized = f
        .ide
        .files
        .process_root(&f.root_id)
        .ok()
        .zip(f.root.canonicalize().ok());
    assert!(
        authorized.is_some_and(|(resolved, expected)| resolved == expected),
        "ASF_QA_CHECKPOINT:ide.ps.root"
    );
    detail("root", 1);
    let started = Instant::now();
    let info = f
        .ide
        .start_terminal(&f.root_id, "powershell", true, 100, 28)
        .unwrap_or_else(|_| panic!("ASF_QA_CHECKPOINT:ide.ps.start"));
    detail("created", 1);
    let terminal = f
        .ide
        .terminal(&info.id)
        .unwrap_or_else(|_| panic!("ASF_QA_CHECKPOINT:ide.ps.child"));
    let process = &terminal.process;
    let mut probe = TerminalProbe::default();
    detail(
        "parent_sentinel",
        u8::from(std::env::var_os("ASF_R11_POWERSHELL_SYNTHETIC_TOKEN").is_some()),
    );
    let command_result = async {
        if info.pid == 0 || process.exit_code().is_some() {
            return Err(("child", "child_exited"));
        }
        detail("child", 1);
        let mut subscriber = process.subscribe().map_err(|_| ("subscribe", "subscribe_failed"))?;
        detail("subscribed", 1);
        detail("snapshot", 1);
        probe.wait_for(process, &mut subscriber, b"__ASF_P06_PS_READY__")
            .await.map_err(|error| ("ready", error))?;
        detail("ready", 1);
        detail("startup_ms", started.elapsed().as_millis());

        let command_time = Instant::now();
        process.write(concat!(
            "if (-not (Test-Path Env:ASF_R11_POWERSHELL_SYNTHETIC_TOKEN)) { ",
            "Set-Content -LiteralPath terminal-proof.txt -Value '__ASF_P06_NATIVE__' -ErrorAction Stop; ",
            "Get-Content -LiteralPath terminal-proof.txt -ErrorAction Stop; ",
            "[Console]::WriteLine('__ASF_P06_' + 'PS_DONE__') }\r\n"
        ).as_bytes()).map_err(|_| ("command", "command_write"))?;
        detail("command_sent", 1);
        probe.wait_for(process, &mut subscriber, b"__ASF_P06_PS_DONE__")
            .await.map_err(|error| ("completion", error))?;
        detail("command_completed", 1);
        detail("command_ms", command_time.elapsed().as_millis());
        detail("credential_filtered", 1);
        let proof = f.root.join("terminal-proof.txt");
        if !proof.is_file() {
            return Err(("proof", "missing_file"));
        }
        detail("proof", 1);
        if !std::fs::read_to_string(proof).is_ok_and(|contents| contents.trim() == "__ASF_P06_NATIVE__") {
            return Err(("content", "invalid_file"));
        }
        detail("content", 1);
        Ok(())
    }.await;
    detail("cursor_queries", probe.queries.min(4096));
    detail("cursor_responses", probe.responses);

    let stop_time = Instant::now();
    let stopped = f.ide.stop_terminal(&info.id).is_ok();
    detail("stopped", u8::from(stopped));
    let reaped = tokio::time::timeout(Duration::from_secs(10), async {
        while process.exit_code().is_none() {
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
    })
    .await
    .is_ok();
    detail("cleanup", u8::from(reaped));
    detail("cleanup_ms", stop_time.elapsed().as_millis());
    if let Err((phase, category)) = command_result {
        detail("failure", category);
        panic!("ASF_QA_CHECKPOINT:ide.ps.{phase}");
    }
    assert!(stopped, "ASF_QA_CHECKPOINT:ide.ps.stop");
    assert!(reaped, "ASF_QA_CHECKPOINT:ide.ps.cleanup");
}
