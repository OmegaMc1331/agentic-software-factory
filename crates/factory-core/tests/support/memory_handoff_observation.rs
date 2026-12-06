//! Fixed, test-only observations for the Memory handoff fixture.

use std::{
    cell::Cell,
    io::Read,
    path::{Path, PathBuf},
    sync::atomic::{AtomicBool, Ordering},
    time::Duration,
};

pub const PREFIX: &str = "ASF_D25_OBSERVATION:";
pub const CASE: &str =
    "safe_profile_handoff_retrieves_new_revision_without_rewriting_original_attempt";

#[derive(Clone, Copy, Debug)]
pub enum Check {
    Unclassified,
    FixtureInit,
    MemoryCreate,
    ConfigRead,
    ConfigAgent,
    ConfigWrite,
    ReopenFixture,
    ProfileACreate,
    ProfileBCreate,
    OpenCurrent,
    BeginRun,
    Planning,
    PrepareStart,
    TaskSelect,
    WorkerFactory,
    ExecuteRun,
    WorkerRegistrationRead,
    WorkerStartupDeadline,
    MemoryUpdateOpen,
    MemoryUpdate,
    HandoffRequest,
    GateRelease,
    WorkerJoin,
    WorkflowResult,
    WorkflowCompleted,
    ReadWorkerSessions,
    WorkerCount,
    OriginalProfile,
    ReplacementProfile,
    OriginalUsageRead,
    OriginalUsageRow,
    OriginalRevision,
    ReplacementUsageRead,
    ReplacementUsageRow,
    ReplacementRevision,
    HandoffStateRead,
    HandoffStateRow,
    HandoffCompleted,
}

thread_local! {
    static AT: Cell<Check> = const { Cell::new(Check::Unclassified) };
}

pub fn install() {
    let first = AtomicBool::new(true);
    std::panic::set_hook(Box::new(move |_| {
        if first.swap(false, Ordering::Relaxed) {
            AT.with(|check| emit("first_assertion", format_args!("{:?}", check.get())));
        }
    }));
    at(Check::FixtureInit);
}

pub fn at(check: Check) {
    AT.with(|current| current.set(check));
}

pub fn emit(name: &str, value: impl std::fmt::Display) {
    eprintln!("{PREFIX}{name}={value}");
}

pub fn bit(name: &str, value: bool) {
    emit(name, u8::from(value));
}

pub fn elapsed(name: &str, value: Duration) {
    emit(name, value.as_millis().min(180_000));
}

pub fn state(value: &str) -> &'static str {
    match value {
        "running" => "running",
        "waiting" => "waiting",
        "ready" => "ready",
        "executing" => "executing",
        "completed" => "completed",
        "success" => "success",
        "succeeded" => "succeeded",
        "failed" => "failed",
        "cancelled" => "cancelled",
        "interrupted" => "interrupted",
        "timed_out" => "timed_out",
        "blocked" => "blocked",
        "rejected" => "rejected",
        _ => "other",
    }
}

pub fn workflow_result<T>(result: &Result<T, factory_core::FactoryError>) -> &'static str {
    use factory_core::FactoryError;
    match result {
        Ok(_) => "returned",
        Err(FactoryError::Db(factory_db::DbError::Busy(_))) => "database_busy",
        Err(FactoryError::Db(_)) => "database_error",
        Err(FactoryError::Memory(_)) => "memory_error",
        Err(FactoryError::AgentProcess(_) | FactoryError::AgentOutputLimit { .. }) => {
            "process_error"
        }
        Err(FactoryError::AgentValidationFailed(_) | FactoryError::Agent(_)) => "agent_validation",
        Err(FactoryError::PolicyBlocked(_) | FactoryError::PolicyViolation(_)) => "policy_error",
        Err(FactoryError::RoutingOverride(_) | FactoryError::TaskRoleUnavailable(_, _)) => {
            "routing_error"
        }
        Err(FactoryError::CapacityBusy(_) | FactoryError::SchedulerLimit(_)) => "scheduler_error",
        Err(FactoryError::Cancelled | FactoryError::Suspended) => "cancelled_or_suspended",
        Err(_) => "other",
    }
}

#[derive(Default)]
pub struct OwnWorkspace(Option<PathBuf>);

impl OwnWorkspace {
    pub fn bind(&mut self, root: &Path) {
        self.0 = Some(root.to_path_buf());
    }
}

impl Drop for OwnWorkspace {
    fn drop(&mut self) {
        let value = match self.0.as_ref().map(|path| path.try_exists()) {
            Some(Ok(false)) => "removed",
            Some(Ok(true)) => "remains",
            Some(Err(_)) => "probe_error",
            None => "unbound",
        };
        emit("fixture_workspace", value);
    }
}

pub struct GateObservations<'a>(pub &'a Path);

impl GateObservations<'_> {
    fn file(&self, field: &str) -> PathBuf {
        self.0.with_extension(field)
    }

    pub fn saw(&self, field: &str) -> bool {
        self.file(field).is_file()
    }

    fn input_revision(&self, field: &str) -> u64 {
        let path = self.file(field);
        if !path.symlink_metadata().is_ok_and(|info| info.is_file()) {
            return 0;
        }
        let mut value = String::new();
        std::fs::File::open(path)
            .and_then(|file| file.take(5).read_to_string(&mut value))
            .ok()
            .filter(|count| *count <= 4)
            .and_then(|_| value.parse::<u64>().ok())
            .filter(|value| *value <= 9999)
            .unwrap_or(0)
    }
}

impl Drop for GateObservations<'_> {
    fn drop(&mut self) {
        for field in [
            "a_invoked",
            "a_arrived",
            "a_preopened",
            "a_gate_left",
            "a_result_ready",
            "b_invoked",
            "b_arrived",
            "b_preopened",
            "b_gate_left",
            "b_result_ready",
        ] {
            bit(field, self.saw(field));
        }
        for field in ["a_input_revision", "b_input_revision"] {
            emit(field, self.input_revision(field));
        }
    }
}
