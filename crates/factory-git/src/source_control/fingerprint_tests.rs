use super::*;
use std::sync::Barrier;
use tempfile::tempdir;

// R34 reference loop, independent of the window planner and read implementation.
fn sequential(root: &Path, changes: &mut [Change], hash: &mut Sha256) -> Result<()> {
    let mut remaining = 64 * 1024 * 1024;
    for change in changes {
        change.supported =
            validate_path(&change.path).is_ok() && check_path(root, &change.path).is_ok();
        if !change.supported {
            continue;
        }
        let path = root.join(&change.path);
        match fs::symlink_metadata(&path) {
            Ok(meta) if !linked(&meta) && meta.is_file() => {
                hash.update(meta.len().to_le_bytes());
                hash.update(format!("{:?}", meta.modified().ok()));
                if meta.len() <= TEXT_LIMIT as u64 && remaining >= meta.len() as usize {
                    let data = read_optional(&path, TEXT_LIMIT)?;
                    remaining -= data.len();
                    hash.update(data);
                } else {
                    change.supported = false;
                }
            }
            Ok(_) => change.supported = false,
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => {}
            Err(error) => return Err(GitError::Io(error)),
        }
    }
    Ok(())
}

fn changes(paths: &[&str]) -> Vec<Change> {
    let raw = paths.iter().map(|p| format!("? {p}\0")).collect::<String>();
    parse_status(raw.as_bytes()).unwrap().changes
}

fn snapshot(root: &Path, input: &[Change], lanes: Option<usize>) -> (String, Vec<bool>) {
    let mut items = input.to_vec();
    let mut hash = Sha256::new();
    hash.update(b"porcelain and index prefix");
    match lanes {
        None => sequential(root, &mut items, &mut hash),
        Some(0) => fingerprint_changes(root, &mut items, &mut hash),
        Some(n) => fingerprint_with_lanes(root, &mut items, &mut hash, n),
    }
    .unwrap();
    (
        format!("{:x}", hash.finalize()),
        items.iter().map(|c| c.supported).collect(),
    )
}

#[test]
fn original_generation_and_support_flags_match_all_lane_counts() {
    let dir = tempdir().unwrap();
    let root = dir.path();
    assert_eq!(snapshot(root, &[], None), snapshot(root, &[], Some(0)));
    let names = (0..WINDOW * 2 + 9)
        .map(|i| format!("entry-{i}"))
        .collect::<Vec<_>>();
    for (i, name) in names.iter().enumerate() {
        fs::write(root.join(name), vec![i as u8; i % 63]).unwrap();
    }
    fs::create_dir(root.join("sub")).unwrap();
    fs::write(root.join("large"), vec![1; SMALL_FILE + 1]).unwrap();
    fs::write(root.join("edge"), vec![2; SMALL_FILE]).unwrap();
    fs::write(root.join("over"), vec![3; TEXT_LIMIT + 1]).unwrap();
    let mut items = changes(&names.iter().rev().map(String::as_str).collect::<Vec<_>>());
    items.extend(changes(&[
        "sub",
        "large",
        "over",
        "../outside",
        ".git/index",
        ".env",
        "edge",
    ]));
    let before = snapshot(root, &items, None);
    for lanes in 0..=READERS {
        assert_eq!(snapshot(root, &items, Some(lanes)), before);
    }
    fs::write(root.join(&names[17]), b"changed").unwrap();
    fs::remove_file(root.join(&names[13])).unwrap();
    let after = snapshot(root, &items, None);
    assert_ne!(before.0, after.0);
    assert!(after.1[names.len() - 14]);
    assert_eq!(snapshot(root, &items, Some(READERS)), after);
}

#[test]
fn aggregate_budget_skips_oversize_but_still_accepts_a_later_fit() {
    let dir = tempdir().unwrap();
    let root = dir.path();
    fs::write(root.join("full"), vec![0; TEXT_LIMIT]).unwrap();
    fs::write(root.join("almost"), vec![1; TEXT_LIMIT - 1]).unwrap();
    fs::write(root.join("two"), b"xx").unwrap();
    fs::write(root.join("one"), b"x").unwrap();
    let mut items = changes(&["full"; 63]);
    items.extend(changes(&["almost", "two", "one", "one"]));
    let expected = snapshot(root, &items, None);
    assert_eq!(&expected.1[63..], &[true, false, true, false]);
    assert_eq!(snapshot(root, &items, Some(READERS)), expected);
}

#[test]
fn concurrent_requests_have_stable_order_and_share_four_lanes() {
    let pool = [const { Mutex::new(()) }; READERS];
    let held = read_lanes(&pool, 1);
    std::thread::scope(|s| {
        let other = s.spawn(|| read_lanes(&pool, WINDOW).len());
        assert_eq!(other.join().unwrap() + held.len(), READERS);
    });
    drop(held);
    assert_eq!(read_lanes(&pool, WINDOW).len(), READERS);
    let dir = tempdir().unwrap();
    let root = dir.path();
    fs::write(root.join("a"), b"one").unwrap();
    fs::write(root.join("b"), b"different").unwrap();
    let items = changes(&["a", "b"].repeat(WINDOW));
    let expected = snapshot(root, &items, None);
    let start = Barrier::new(8);
    std::thread::scope(|s| {
        for _ in 0..8 {
            s.spawn(|| {
                start.wait();
                assert_eq!(snapshot(root, &items, Some(0)), expected);
            });
        }
    });
}

fn selected<'a>(root: &Path, relative: &'a str) -> FingerprintFile<'a> {
    FingerprintFile {
        relative,
        metadata: fs::symlink_metadata(root.join(relative)).unwrap(),
    }
}

#[test]
fn checked_handle_rejects_mutation_and_path_replacement_during_observation() {
    let dir = tempdir().unwrap();
    let root = dir.path();
    let path = root.join("a");
    fs::write(&path, b"old").unwrap();
    let original = selected(root, "a");
    let handle = File::open(&path).unwrap();
    original.check(&handle.metadata().unwrap()).unwrap();
    std::thread::scope(|s| {
        s.spawn(|| fs::write(&path, b"changed").unwrap());
    });
    assert!(matches!(
        original.verify_read(root, &handle),
        Err(GitError::Stale)
    ));
    let changed = selected(root, "a");
    fs::rename(&path, root.join("saved")).unwrap();
    fs::write(&path, b"replace").unwrap();
    File::options()
        .write(true)
        .open(&path)
        .unwrap()
        .set_modified(std::time::UNIX_EPOCH + std::time::Duration::from_secs(100))
        .unwrap();
    assert!(matches!(
        changed.verify_read(root, &handle),
        Err(GitError::Stale)
    ));
    let next = selected(root, "a");
    fs::write(&path, b"").unwrap();
    assert!(matches!(next.read(root), Err(GitError::Stale)));
}

#[test]
fn failed_window_aborts_in_order_and_releases_readers() {
    let dir = tempdir().unwrap();
    let root = dir.path();
    for p in ["early", "later", "ok"] {
        fs::write(root.join(p), b"data").unwrap();
    }
    let inputs = ["early", "ok", "later", "ok"].map(|p| selected(root, p));
    fs::remove_file(root.join("early")).unwrap();
    fs::write(root.join("later"), b"truncated or extended").unwrap();
    let mut hash = Sha256::new();
    let empty = hash.clone().finalize();
    assert!(matches!(
        hash_window(root, &inputs, READERS, &mut hash),
        Err(GitError::Stale)
    ));
    assert_eq!(hash.finalize(), empty);
    // Scope exit is the cancellation boundary. No observer survives the error.
    fs::rename(root.join("ok"), root.join("reused")).unwrap();
    let next = changes(&["reused"; WINDOW]);
    assert_eq!(snapshot(root, &next, Some(0)), snapshot(root, &next, None));
}

#[test]
fn file_access_error_aborts_the_entire_window() {
    let dir = tempdir().unwrap();
    let root = dir.path();
    let path = root.join("private");
    fs::write(&path, b"data").unwrap();
    #[cfg(windows)]
    let exclusive = {
        use std::os::windows::fs::OpenOptionsExt;
        File::options()
            .read(true)
            .share_mode(0)
            .open(&path)
            .unwrap()
    };
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        fs::set_permissions(&path, fs::Permissions::from_mode(0o0)).unwrap();
        if File::open(&path).is_ok() {
            // Privileged Unix runners can bypass mode bits. Force ENOTDIR instead.
            let mut item = selected(root, "private");
            item.relative = "private/child";
            assert!(matches!(item.read(root), Err(GitError::Io(_))));
            return;
        }
    }
    let files = [0; READERS].map(|_| selected(root, "private"));
    assert!(matches!(
        hash_window(root, &files, READERS, &mut Sha256::new()),
        Err(GitError::Io(_))
    ));
    #[cfg(windows)]
    drop(exclusive);
}

#[test]
fn directory_link_substitution_is_rejected_before_use() {
    let dir = tempdir().unwrap();
    let root = dir.path();
    let target = root.join("original");
    let sub = root.join("sub");
    fs::create_dir(&sub).unwrap();
    fs::write(sub.join("file"), b"data").unwrap();
    let item = selected(root, "sub/file");
    fs::rename(&sub, &target).unwrap();
    #[cfg(unix)]
    std::os::unix::fs::symlink(&target, &sub).unwrap();
    #[cfg(windows)]
    assert!(std::process::Command::new("cmd.exe")
        .args(["/d", "/c", "mklink", "/J", "sub", "original"])
        .current_dir(root)
        .output()
        .unwrap()
        .status
        .success());
    assert!(matches!(item.read(root), Err(GitError::Protected(_))));
    assert!(!snapshot(root, &changes(&["sub/file"]), Some(0)).1[0]);
}

#[test]
fn ordered_chunks_preserve_first_error_and_join_siblings_before_return() {
    use std::sync::atomic::{AtomicUsize, Ordering};
    let completed = AtomicUsize::new(0);
    let entries = [0, 1, 2, 3];
    let result = ordered_window(&entries, READERS, "read_chunk", |&i| {
        completed.fetch_add(1, Ordering::SeqCst);
        match i {
            0 => Err(GitError::Stale),
            1 => Err(GitError::Busy),
            _ => Ok(i),
        }
    });
    assert!(matches!(result, Err(GitError::Stale)));
    assert_eq!(completed.load(Ordering::SeqCst), READERS);
}
