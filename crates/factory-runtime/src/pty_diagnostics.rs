//! Test-only observations for the native slow-subscriber regression.
use std::time::Instant;

use crate::{MAX_TERMINAL_SUBSCRIBER_BYTES, MAX_TERMINAL_SUBSCRIBER_CHUNKS};

struct Overrun {
    code: u8,
    bytes: usize,
    chunks: usize,
    incoming: usize,
    at_us: u64,
}

pub(super) struct Metrics {
    start: Instant,
    initial: [usize; 2],
    peak_bytes: usize,
    peak_chunks: usize,
    enqueued_bytes: u64,
    enqueued_chunks: u64,
    dequeued_bytes: u64,
    dequeued_chunks: u64,
    first_dequeue_us: Option<u64>,
    last_dequeue_us: Option<u64>,
    arrivals: [u64; 4],
    notifies: u64,
    waits: u64,
    wakes: u64,
    max_wait_us: u64,
    close_code: u8,
    overflow: Option<Overrun>,
}

impl Metrics {
    pub(super) fn new(bytes: usize, chunks: usize) -> Self {
        Self {
            start: Instant::now(),
            initial: [bytes, chunks],
            peak_bytes: bytes,
            peak_chunks: chunks,
            enqueued_bytes: 0,
            enqueued_chunks: 0,
            dequeued_bytes: 0,
            dequeued_chunks: 0,
            first_dequeue_us: None,
            last_dequeue_us: None,
            arrivals: [0; 4],
            notifies: 0,
            waits: 0,
            wakes: 0,
            max_wait_us: 0,
            close_code: 0,
            overflow: None,
        }
    }

    fn elapsed_us(&self) -> u64 {
        self.start.elapsed().as_micros().min(u128::from(u64::MAX)) as u64
    }

    pub(super) fn arrival(&mut self, incoming: usize, queued_bytes: usize, queued_chunks: usize) {
        let bucket = match incoming {
            0..=512 => 0,
            513..=2048 => 1,
            2049..=4096 => 2,
            _ => 3,
        };
        self.arrivals[bucket] += 1;
        self.notifies += 1;
        let bytes = queued_bytes.saturating_add(incoming);
        let over_bytes = bytes > MAX_TERMINAL_SUBSCRIBER_BYTES;
        let over_chunks = queued_chunks >= MAX_TERMINAL_SUBSCRIBER_CHUNKS;
        if over_bytes || over_chunks {
            self.overflow = Some(Overrun {
                code: u8::from(over_bytes) | (u8::from(over_chunks) << 1),
                bytes: queued_bytes,
                chunks: queued_chunks,
                incoming,
                at_us: self.elapsed_us(),
            });
            self.close_code = 1;
        } else {
            self.enqueued_bytes += incoming as u64;
            self.enqueued_chunks += 1;
            self.peak_bytes = self.peak_bytes.max(bytes);
            self.peak_chunks = self.peak_chunks.max(queued_chunks + 1);
        }
    }

    pub(super) fn dequeue(&mut self, length: usize) {
        let elapsed = self.elapsed_us();
        self.first_dequeue_us.get_or_insert(elapsed);
        self.last_dequeue_us = Some(elapsed);
        self.dequeued_bytes += length as u64;
        self.dequeued_chunks += 1;
    }

    pub(super) fn close(&mut self, code: u8) {
        if self.close_code == 0 {
            self.close_code = code;
        }
        self.notifies += 1;
    }

    pub(super) fn waiting(&mut self) -> Instant {
        self.waits += 1;
        Instant::now()
    }

    pub(super) fn woken(&mut self, start: Instant) {
        self.wakes += 1;
        self.max_wait_us = self
            .max_wait_us
            .max(start.elapsed().as_micros().min(u128::from(u64::MAX)) as u64);
    }

    pub(super) fn observation(&self) -> serde_json::Value {
        let overflow = self.overflow.as_ref().map(|event| {
            serde_json::json!([
                event.code,
                event.bytes,
                event.chunks,
                event.incoming,
                event.at_us
            ])
        });
        serde_json::json!({
            "initial": self.initial,
            "peak": [self.peak_bytes, self.peak_chunks],
            "enqueued": [self.enqueued_bytes, self.enqueued_chunks],
            "dequeued": [self.dequeued_bytes, self.dequeued_chunks],
            "first_dequeue_us": self.first_dequeue_us,
            "last_dequeue_us": self.last_dequeue_us,
            "arrivals": self.arrivals,
            "notifies": self.notifies,
            "waits": self.waits,
            "wakes": self.wakes,
            "max_wait_us": self.max_wait_us,
            "close_code": self.close_code,
            "overflow": overflow,
        })
    }
}
