#[path = "support/terminal_stream.rs"]
mod terminal_stream;

use terminal_stream::{Progress, TerminalStream};

const READY: &[u8] = b"fixture-ready";

#[test]
fn cursor_query_and_readiness_in_initial_snapshot_are_processed() {
    let mut stream = TerminalStream::default();
    assert_eq!(
        stream.observe(Some(b"\x1b[6nfixture-ready"), READY),
        (1, Progress::Marker)
    );
    assert_eq!(stream.observe(Some(b""), READY), (0, Progress::Waiting));
}

#[test]
fn standalone_cursor_query_triggered_by_one_chunk() {
    let mut stream = TerminalStream::default();
    assert_eq!(
        stream.observe(Some(b"\x1b[6n"), READY),
        (1, Progress::Waiting)
    );
}

#[test]
fn fragmented_queries_and_markers_are_reassembled() {
    for index in 1..4 {
        let sequence = b"\x1b[6n";
        let mut stream = TerminalStream::default();
        assert_eq!(
            stream.observe(Some(&sequence[..index]), READY),
            (0, Progress::Waiting)
        );
        assert_eq!(
            stream.observe(Some(&sequence[index..]), READY),
            (1, Progress::Waiting)
        );
    }
    let mut stream = TerminalStream::default();
    assert_eq!(
        stream.observe(Some(b"fixture-"), READY),
        (0, Progress::Waiting)
    );
    assert_eq!(stream.observe(Some(b"ready"), READY), (0, Progress::Marker));
}

#[test]
fn multiple_cursor_queries_are_each_counted_once() {
    let mut stream = TerminalStream::default();
    assert_eq!(
        stream.observe(Some(b"\x1b[6n\x1b[6n\x1b"), READY),
        (2, Progress::Waiting)
    );
    assert_eq!(stream.observe(Some(b"[6n"), READY), (1, Progress::Waiting));
    assert_eq!(
        stream.observe(Some(b"\x1b[0m"), READY),
        (0, Progress::Waiting)
    );
}

#[test]
fn unrelated_terminal_control_sequences_do_not_signal_readiness() {
    let mut stream = TerminalStream::default();
    assert_eq!(
        stream.observe(Some(b"\x1b[6R\x1b[?6n\x1b[1;1H"), READY),
        (0, Progress::Waiting)
    );
}

#[test]
fn stream_termination_before_readiness_is_an_explicit_outcome() {
    let mut stream = TerminalStream::default();
    assert_eq!(
        stream.observe(Some(b"fixture-"), READY),
        (0, Progress::Waiting)
    );
    assert_eq!(stream.observe(None, READY), (0, Progress::Closed));
}
