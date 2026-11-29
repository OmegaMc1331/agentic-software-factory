const CURSOR_QUERY: &[u8] = b"\x1b[6n";
const MAX_MARKER: usize = 48;

#[derive(Debug, PartialEq, Eq)]
pub enum Progress {
    Waiting,
    Marker,
    Closed,
}

#[derive(Default)]
pub struct TerminalStream {
    tail: Vec<u8>,
}

impl TerminalStream {
    pub fn observe(&mut self, bytes: Option<&[u8]>, marker: &[u8]) -> (usize, Progress) {
        assert!((1..=MAX_MARKER).contains(&marker.len()));
        let Some(bytes) = bytes else {
            return (0, Progress::Closed);
        };
        let boundary = self.tail.len();
        self.tail.extend_from_slice(bytes);
        // Count a match only when its last byte arrived in this observation.
        let cursor_queries = self
            .tail
            .windows(CURSOR_QUERY.len())
            .skip((boundary + 1).saturating_sub(CURSOR_QUERY.len()))
            .filter(|window| *window == CURSOR_QUERY)
            .count();
        let found = self
            .tail
            .windows(marker.len())
            .skip((boundary + 1).saturating_sub(marker.len()))
            .any(|window| window == marker);
        self.tail
            .drain(..self.tail.len().saturating_sub(MAX_MARKER - 1));
        (
            cursor_queries,
            if found {
                Progress::Marker
            } else {
                Progress::Waiting
            },
        )
    }
}
