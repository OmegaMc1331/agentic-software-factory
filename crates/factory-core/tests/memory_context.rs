use factory_core::{
    AgentEntry, Config, Factory, FactoryError, ProjectExecution, TaskBudget, WorkflowResult,
};
use factory_db::FactoryDb;
use factory_memory::{Error as MemoryError, SourceScreenField};
use factory_types::{memory::*, AgentSession, AttemptStatus, TaskAttempt};
use std::{
    collections::BTreeMap,
    fs::File,
    io::Read,
    path::Path,
    process::Command,
    sync::{atomic::AtomicBool, Arc},
    time::{Duration, Instant},
};

#[path = "support/memory_fixture.rs"]
mod memory_fixture;
use memory_fixture::in_fixture_process;

const PROJECT: &str = "p_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
const SCRIPT: &str = r#"
import json,pathlib,sys,time,os
text=sys.stdin.read()
mode=sys.argv[1]
marker='UNTRUSTED_PROJECT_MEMORY_JSON\n'
mem=json.loads(text.split(marker)[1].split('\nEND_PROJECT_MEMORY')[0]) if marker in text else {'records':[]}
if 'ASF_MEMORY_EXTRACTION_V1' in text:
 if 'QUOTA_CODEX_FIXTURE' in text or os.environ.get('ASF_TEST_MEMORY_QUOTA')=='1':
  sys.stderr.write("OpenAI Codex v0.0.0-controlled-fixture\nERROR: You've hit your usage limit. Try again later.\n");sys.exit(1)
 data=json.loads(text.split('UNTRUSTED_EVIDENCE_JSON\n')[1].split('\nEND_EVIDENCE')[0])
 if 'INVALID_EXTRACT_FIXTURE' in text: print('not valid JSON');sys.exit(0)
 quote=data['sources'][0]['content'][:40]
 print(json.dumps({'candidates':[{'category':'general_facts','title':'Database integration observation','content':'The recorded integration contains database task evidence.','subject':'integration_observation','scope':'api','citations':[{'sourceIndex':0,'quote':quote}]}]}));sys.exit(0)
if 'ASF_ORCHESTRATOR_V1' in text:
 print(json.dumps({'action':'respond','content':'Supplied project memories: '+','.join(m['id']+':'+str(m['revision']) for m in mem['records'])}));sys.exit(0)
if mode=='planner':
 print(json.dumps({'objective':'Database adapter fixture','tasks':[{'id':'database','title':'Database adapter','objective':'Implement database repository adapter fixture','dependencies':[],'acceptanceCriteria':['source change recorded'],'role':'worker'}]}))
elif mode=='reviewer':
 print(json.dumps({'decision':'approve','reason':'Controlled review inspects actual captured change; memory references '+','.join(m['id'] for m in mem['records']),'feedback':[]}))
else:
 gate=os.environ.get('ASF_TEST_MEMORY_HANDOFF_GATE')
 if gate:
  deadline=time.monotonic()+25
  original=os.environ['ASF_TEST_MEMORY_HANDOFF_ORIGINAL']
  if original in text.splitlines() and 'REPLACEMENT_MEMORY' not in text:
   with pathlib.Path(gate).with_suffix('.ready').open('x',encoding='ascii',newline='\n') as ready:
    ready.write(f'{original}:{os.getpid()}\n')
  while not pathlib.Path(gate).exists() and time.monotonic()<deadline: time.sleep(0.02)
  if not pathlib.Path(gate).exists(): raise RuntimeError('Controlled handoff gate deadline exceeded')
 elif 'LONG_BOUNDARY' in text: time.sleep(1.5)
 filename='replacement.py' if 'REPLACEMENT_MEMORY' in text else 'result.py'
 pathlib.Path(filename).write_text('ADAPTER = True\n',encoding='utf8')
 print(json.dumps({'commands':[],'summary':'Controlled source change; supplied memory revisions '+','.join(str(m['revision']) for m in mem['records']),'tests':[]}))
"#;
fn git(root: &Path, args: &[&str]) {
    let o = Command::new("git")
        .arg("-C")
        .arg(root)
        .args(args)
        .output()
        .unwrap();
    assert!(o.status.success(), "{}", String::from_utf8_lossy(&o.stderr));
}
fn fixture() -> (tempfile::TempDir, Arc<ProjectExecution>, Factory) {
    let dir = tempfile::tempdir().unwrap();
    std::fs::write(dir.path().join(".gitignore"), ".factory/\n__pycache__/\n").unwrap();
    std::fs::write(
        dir.path().join("ARCHITECTURE.md"),
        "Database access uses repository adapters.\n",
    )
    .unwrap();
    std::fs::write(dir.path().join("result.py"), "ADAPTER = False\n").unwrap();
    git(dir.path(), &["init", "-q", "-b", "main"]);
    git(dir.path(), &["config", "user.name", "Memory Runtime Test"]);
    git(
        dir.path(),
        &["config", "user.email", "memory@example.invalid"],
    );
    git(dir.path(), &["add", "."]);
    git(dir.path(), &["commit", "-qm", "baseline"]);
    Factory::init(dir.path()).unwrap();
    let script = dir.path().join(".factory/memory-agent.py");
    std::fs::write(&script, SCRIPT).unwrap();
    let python = ["python", "python3"]
        .into_iter()
        .find(|p| {
            Command::new(p)
                .arg("--version")
                .output()
                .is_ok_and(|o| o.status.success())
        })
        .unwrap();
    let mut config = Config::default();
    for role in ["planner", "worker", "reviewer"] {
        config.agents.insert(
            role.into(),
            AgentEntry {
                kind: None,
                command: python.into(),
                args: vec![script.to_string_lossy().into_owned(), role.into()],
                env: BTreeMap::from([("PYTHONDONTWRITEBYTECODE".into(), "1".into())]),
                prompt_transport: Some(factory_agent::PromptTransport::Stdin),
                interactive_args: None,
                capabilities: vec![],
                max_concurrency: Some(2),
            },
        );
        config.role_assignments.push(factory_core::RoleAssignment {
            role: role.into(),
            agent: role.into(),
            preferred: true,
        });
    }
    config.policies.roles.insert(
        "reviewer".into(),
        factory_policy::PolicyPreset::Review.scope(),
    );
    config.write_atomic(dir.path()).unwrap();
    let context = Arc::new(ProjectExecution::new(
        dir.path().to_string_lossy().into_owned(),
        Arc::new(TaskBudget::new(2)),
    ));
    context.bind_project_id(PROJECT).unwrap();
    let f = Factory::open_with_execution(dir.path(), context.clone()).unwrap();
    (dir, context, f)
}
fn database(root: &Path) -> FactoryDb {
    FactoryDb::open(&root.join(".factory/db.sqlite3")).unwrap()
}

fn evidence(group: &str, field: &str, value: impl std::fmt::Display) {
    eprintln!("ASF_QA_DETAIL:core.{group}.{field}={value}");
}

fn flag(group: &str, field: &str, observed: bool) {
    evidence(group, field, u8::from(observed));
}

fn outcome<T>(group: &str, stage: &str, result: &Result<T, FactoryError>) {
    let category = match result {
        Ok(_) => "ok",
        Err(FactoryError::Memory(MemoryError::SensitiveSource(screen))) => {
            evidence(group, "screen_field", screen.field.code());
            flag(group, "screen_environment", screen.environment);
            "sensitive_source"
        }
        Err(FactoryError::Memory(MemoryError::Sensitive)) => "sensitive_content",
        Err(FactoryError::Memory(MemoryError::RepositorySource(_) | MemoryError::Source)) => {
            "source_unavailable"
        }
        Err(FactoryError::Memory(MemoryError::Policy) | FactoryError::PolicyBlocked(_)) => {
            "policy_denied"
        }
        Err(FactoryError::AgentResourceExhausted(_)) => "provider_quota",
        Err(FactoryError::AgentProcess(_)) => "agent_process",
        Err(FactoryError::Cancelled) => "cancelled",
        Err(_) => "unknown",
    };
    evidence(group, stage, category);
}

fn configure_review(f: &Factory, group: &str) {
    let service = f
        .project_memory()
        .expect("ASF_QA_CHECKPOINT:core.fixture.service");
    let mut settings = service
        .settings()
        .expect("ASF_QA_CHECKPOINT:core.fixture.settings");
    settings.extraction_mode = ExtractionMode::Review;
    let saved = service
        .save_settings(&settings)
        .expect("ASF_QA_CHECKPOINT:core.fixture.settings");
    flag(
        group,
        "settings_review",
        saved.extraction_mode == ExtractionMode::Review,
    );
}

fn source_probe(f: &Factory, group: &str, field: &str, source: &MemorySource) {
    let inspected = f
        .project_memory()
        .and_then(|service| Ok(service.resolve_source(source, None)?));
    // The extraction invocation reports a typed screening failure separately.
    // Report only whether this read-only probe resolved the source and a revision.
    flag(
        group,
        field,
        inspected.is_ok_and(|source| !source.provenance.source_revision.is_empty()),
    );
}

fn memory(f: &Factory) -> ProjectMemory {
    f.project_memory()
        .unwrap()
        .create(
            &MemoryInput {
                category: MemoryCategory::CodingConventions,
                title: "Database repository adapters".into(),
                content: "Use repository adapters for database access.".into(),
                subject: "data_access".into(),
                scope: "api".into(),
                status: MemoryStatus::Active,
                sources: vec![MemorySource {
                    project_id: PROJECT.into(),
                    reference: MemorySourceRef::Manual {
                        note: "Explicit test project convention".into(),
                    },
                }],
            },
            "test fixture",
        )
        .unwrap()
}
fn input(m: &ProjectMemory) -> MemoryInput {
    MemoryInput {
        category: m.category,
        title: m.title.clone(),
        content: m.content.clone(),
        subject: m.subject.clone(),
        scope: m.scope.clone(),
        status: m.status,
        sources: m.provenance.iter().map(|p| p.source.clone()).collect(),
    }
}

#[test]
fn actual_command_invocations_receive_current_revision_and_keep_prior_audit_immutable() {
    if !in_fixture_process(&[]) {
        return;
    }
    let (dir, _context, f) = fixture();
    let m = memory(&f);
    let cancel = AtomicBool::new(false);
    let (first, response) = f
        .converse_with_memory_query("ASF_ORCHESTRATOR_V1", "database adapters", &cancel)
        .unwrap();
    assert!(response.contains(&m.id));
    let mut d = input(&m);
    d.content.push_str(" Verify compatibility.");
    let n = f
        .project_memory()
        .unwrap()
        .update(&m.id, 1, &d, "correct")
        .unwrap();
    let (second, response) = f
        .converse_with_memory_query("ASF_ORCHESTRATOR_V1", "database adapters", &cancel)
        .unwrap();
    assert!(response.contains(":2"));
    d.status = MemoryStatus::Disabled;
    f.project_memory()
        .unwrap()
        .update(&m.id, n.revision, &d, "disable")
        .unwrap();
    let (third, response) = f
        .converse_with_memory_query("ASF_ORCHESTRATOR_V1", "database adapters", &cancel)
        .unwrap();
    assert!(!response.contains(&m.id));
    let db = database(dir.path());
    assert_eq!(
        db.memory_usage(PROJECT, Some(first), None).unwrap()[0].memories[0].revision,
        1
    );
    assert_eq!(
        db.memory_usage(PROJECT, Some(second), None).unwrap()[0].memories[0].revision,
        2
    );
    assert!(db.memory_usage(PROJECT, Some(third), None).unwrap()[0]
        .memories
        .is_empty());
}
#[test]
fn planner_worker_and_read_only_reviewer_receive_audited_memory_through_existing_engine() {
    if !in_fixture_process(&[]) {
        return;
    }
    let (dir, _context, f) = fixture();
    let m = memory(&f);
    let run = f
        .begin_run("Implement database repository adapter", None)
        .unwrap();
    let cancel = AtomicBool::new(false);
    f.plan_run(run.id, &cancel).unwrap();
    f.prepare_start(run.id).unwrap();
    assert_eq!(
        f.execute_active_run(run.id, &cancel).unwrap(),
        WorkflowResult::Completed
    );
    let db = database(dir.path());
    let sessions = db.list_agent_sessions(Some(run.id)).unwrap();
    for role in ["planner", "worker", "reviewer"] {
        let session = sessions.iter().find(|s| s.role == role).unwrap();
        let usage = db.memory_usage(PROJECT, Some(session.id), None).unwrap();
        assert_eq!(usage[0].memories[0].memory_id, m.id);
        if role == "reviewer" {
            assert_eq!(
                session.policy_audit.as_ref().unwrap().filesystem,
                "read_only"
            );
        }
    }
    let attempt = db
        .list_task_attempts(run.id)
        .unwrap()
        .into_iter()
        .find(|a| a.review.is_some())
        .unwrap();
    let service = f.project_memory().unwrap();
    for reference in [
        MemorySourceRef::Mission { run_id: run.id },
        MemorySourceRef::TaskAttempt {
            attempt_id: attempt.id,
        },
        MemorySourceRef::Review {
            attempt_id: attempt.id,
        },
        MemorySourceRef::AgentSession {
            session_id: sessions[0].id,
        },
        MemorySourceRef::IntegrationCommit {
            run_id: run.id,
            commit_sha: db.get_run_integration(run.id).unwrap().unwrap(),
        },
    ] {
        let source = MemorySource {
            project_id: PROJECT.into(),
            reference,
        };
        let evidence = service
            .resolve_source(&source, None)
            .unwrap_or_else(|e| panic!("{source:?}: {e}"));
        assert!(!evidence.provenance.source_revision.is_empty());
        assert!(!evidence.content.is_empty());
        let forged = MemorySource {
            project_id: "p_bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb".into(),
            ..source
        };
        assert!(service.resolve_source(&forged, None).is_err());
    }
    assert!(db.get_run_integration(run.id).unwrap().is_some());
    assert!(db.list_task_attempts(run.id).unwrap().iter().any(|a| a
        .review
        .as_ref()
        .is_some_and(|r| r.decision == factory_types::ReviewDecision::Approve)));
}
#[test]
fn extractor_quota_is_classified_linked_and_never_automatically_retried() {
    if !in_fixture_process(&[]) {
        return;
    }
    let group = "quota";
    let (dir, context, f) = fixture();
    flag(group, "fixture_ready", true);
    let mut config = Config::load(dir.path()).unwrap();
    config.agents.get_mut("planner").unwrap().kind = Some(factory_agent::AgentKind::Codex);
    config.write_atomic(dir.path()).unwrap();
    drop(f);
    let f = Factory::open_with_execution(dir.path(), context).unwrap();
    configure_review(&f, group);
    let configured = Config::load(dir.path()).unwrap();
    flag(
        group,
        "codex_configured",
        configured.agents["planner"].effective_kind() == factory_agent::AgentKind::Codex,
    );
    std::fs::write(dir.path().join("ARCHITECTURE.md"), "QUOTA_CODEX_FIXTURE").unwrap();
    let root = factory_files_source_root(&f, dir.path());
    let source = MemorySource {
        project_id: PROJECT.into(),
        reference: MemorySourceRef::RepositoryFile {
            root_id: root,
            path: "ARCHITECTURE.md".into(),
            revision: None,
        },
    };
    source_probe(&f, group, "source_resolved", &source);
    let first = f.extract_project_memory(std::slice::from_ref(&source), &AtomicBool::new(false));
    outcome(group, "extraction_outcome", &first);
    let db = database(dir.path());
    let extractions = db.memory_extractions(PROJECT).unwrap();
    evidence(group, "extractions", extractions.len());
    let sessions = db.list_agent_sessions(None).unwrap();
    flag(
        group,
        "planner_session",
        sessions
            .iter()
            .any(|session| session.role == "planner" && session.agent == "planner"),
    );
    flag(
        group,
        "process_started",
        sessions.iter().any(|session| {
            session
                .output_meta
                .as_ref()
                .and_then(|meta| meta.process_id)
                .is_some()
        }),
    );
    assert!(
        matches!(first, Err(FactoryError::AgentResourceExhausted(_))),
        "ASF_QA_CHECKPOINT:core.quota.classification"
    );
    let e = extractions
        .first()
        .expect("ASF_QA_CHECKPOINT:core.quota.recorded");
    flag(group, "failed_record", e.state == "failed");
    assert!(
        e.error
            .as_deref()
            .unwrap()
            .starts_with("PROVIDER_USAGE_LIMIT"),
        "ASF_QA_CHECKPOINT:core.quota.persisted_classification"
    );
    flag(group, "provider_limit_recorded", true);
    flag(
        group,
        "session_linked",
        e.agent_session_id
            .is_some_and(|id| sessions.iter().any(|session| session.id == id)),
    );
    assert!(
        e.agent_session_id.is_some(),
        "ASF_QA_CHECKPOINT:core.quota.link"
    );
    let count = sessions.len();
    let again = f
        .extract_project_memory(&[source], &AtomicBool::new(false))
        .unwrap();
    assert_eq!(
        again["state"], "already_recorded",
        "ASF_QA_CHECKPOINT:core.quota.duplicate"
    );
    flag(group, "already_recorded", true);
    let after = db.list_agent_sessions(None).unwrap().len();
    flag(group, "no_retry", after == count);
    assert_eq!(after, count, "ASF_QA_CHECKPOINT:core.quota.retry");
}
fn factory_files_source_root(f: &Factory, root: &Path) -> String {
    let _ = f.project_memory().unwrap();
    factory_files::FileService::new(PROJECT, root, factory_files::Limits::default())
        .unwrap()
        .primary_root()
        .id
}

fn acknowledged_worker(path: &Path, marker: &str) -> Option<u32> {
    if !path.symlink_metadata().ok()?.is_file() {
        return None;
    }
    let mut contents = String::new();
    File::open(path)
        .ok()?
        .take(128)
        .read_to_string(&mut contents)
        .ok()?;
    if contents.len() == 128 {
        return None;
    }
    let text = contents
        .strip_prefix(marker)?
        .strip_prefix(':')?
        .strip_suffix('\n')?;
    let pid: u32 = text.parse().ok()?;
    (pid > 0 && pid.to_string() == text).then_some(pid)
}

fn handoff_usage<'a>(
    usages: &'a [MemoryUsage],
    session_id: i64,
    memory_id: &str,
    revision: i64,
) -> Option<&'a MemoryUsage> {
    let [usage] = usages else { return None };
    if usage.project_id != PROJECT || usage.agent_session_id != session_id || usage.role != "worker"
    {
        return None;
    }
    let mut records = usage
        .memories
        .iter()
        .filter(|record| record.memory_id == memory_id);
    let record = records.next()?;
    (record.revision == revision && records.next().is_none()).then_some(usage)
}

struct OriginalWorker<'a> {
    run_id: i64,
    task_id: i64,
    profile_id: &'a str,
    memory_id: &'a str,
}

impl OriginalWorker<'_> {
    fn ready_usage<'a>(
        &self,
        pid: Option<u32>,
        session: &AgentSession,
        attempt: &TaskAttempt,
        usages: &'a [MemoryUsage],
    ) -> Option<&'a MemoryUsage> {
        let pid = pid?;
        if session.run_id != Some(self.run_id)
            || session.task_id != Some(self.task_id)
            || session.attempt_id != Some(attempt.id)
            || session.agent != self.profile_id
            || session.role != "worker"
            || session.status != "running"
            || session.output_meta.as_ref()?.process_id != Some(pid)
            || attempt.task_id != self.task_id
            || attempt.attempt_number != 1
            || attempt.agent != self.profile_id
            || attempt.role.as_deref() != Some("worker")
            || attempt.status != AttemptStatus::Running
        {
            return None;
        }
        handoff_usage(usages, session.id, self.memory_id, 1)
    }

    fn at_gate(
        &self,
        db: &FactoryDb,
        acknowledgement: &Path,
        marker: &str,
    ) -> Option<(AgentSession, MemoryUsage)> {
        let pid = acknowledged_worker(acknowledgement, marker)?;
        let session = db
            .list_agent_sessions(Some(self.run_id))
            .unwrap()
            .into_iter()
            .find(|row| {
                row.output_meta
                    .as_ref()
                    .and_then(|output| output.process_id)
                    == Some(pid)
            })?;
        let attempt = db.get_task_attempt(session.attempt_id?).unwrap()?;
        let usages = db.memory_usage(PROJECT, Some(session.id), None).unwrap();
        let usage = self
            .ready_usage(Some(pid), &session, &attempt, &usages)?
            .clone();
        Some((session, usage))
    }
}

#[test]
fn safe_profile_handoff_retrieves_new_revision_without_rewriting_original_attempt() {
    if !in_fixture_process(&[]) {
        return;
    }
    let (dir, context, f) = fixture();
    let m = memory(&f);
    struct ReleaseGate<'a>(&'a Path);
    impl Drop for ReleaseGate<'_> {
        fn drop(&mut self) {
            let _ = std::fs::write(self.0, "release owned fixture");
        }
    }
    let gate = dir.path().join(".factory/memory-handoff-gate");
    let acknowledgement = gate.with_extension("ready");
    let marker = format!("MEMORY_HANDOFF_ORIGINAL_{}", uuid::Uuid::new_v4().simple());
    let mut config = Config::load(dir.path()).unwrap();
    let env = &mut config.agents.get_mut("worker").unwrap().env;
    env.insert(
        "ASF_TEST_MEMORY_HANDOFF_GATE".into(),
        gate.to_string_lossy().into_owned(),
    );
    env.insert("ASF_TEST_MEMORY_HANDOFF_ORIGINAL".into(), marker.clone());
    config.write_atomic(dir.path()).unwrap();
    drop(f);
    let f = Factory::open_with_execution(dir.path(), context.clone()).unwrap();
    let profile =
        |name: &str, instructions: &str, preferred: bool| factory_types::AgentProfileInput {
            name: name.into(),
            description: String::new(),
            provider_adapter_id: "worker".into(),
            model_id: None,
            reasoning_effort: None,
            roles: vec!["worker".into()],
            instructions: instructions.into(),
            permissions: factory_policy::PolicyScope::default(),
            max_concurrency: 2,
            timeout_secs: 30,
            enabled: true,
            automatic_delegation: true,
            preferred,
        };
    let a = f
        .save_agent_profile(None, None, profile("Memory A", &marker, true))
        .unwrap();
    let b = f
        .save_agent_profile(None, None, profile("Memory B", "REPLACEMENT_MEMORY", false))
        .unwrap();
    let current = Factory::open_with_execution(dir.path(), context.clone()).unwrap();
    let run = current
        .begin_run("Database adapter LONG_BOUNDARY", None)
        .unwrap();
    let cancel = AtomicBool::new(false);
    current.plan_run(run.id, &cancel).unwrap();
    current.prepare_start(run.id).unwrap();
    let task = current.list_tasks(run.id).unwrap()[0].id;
    let db = database(dir.path());
    let owner = OriginalWorker {
        run_id: run.id,
        task_id: task,
        profile_id: &a.id,
        memory_id: &m.id,
    };
    let (original, initial_usage, accepted) = std::thread::scope(|scope| {
        // Release the worker before the scope joins it, including on assertion failure.
        let release = ReleaseGate(&gate);
        let handle = scope.spawn(|| {
            Factory::open_with_execution(dir.path(), context.clone())
                .unwrap()
                .execute_active_run(run.id, &AtomicBool::new(false))
        });
        let deadline = Instant::now() + Duration::from_secs(20);
        let (original, initial_usage) = loop {
            assert!(
                Instant::now() < deadline,
                "ASF_QA_CHECKPOINT:core.handoff.worker_ready"
            );
            if let Some(ready) = owner.at_gate(&db, &acknowledgement, &marker) {
                break ready;
            }
            std::thread::sleep(Duration::from_millis(20));
        };
        let mut d = input(&m);
        d.content.push_str(" New continuation convention.");
        current
            .project_memory()
            .unwrap()
            .update(&m.id, 1, &d, "new handoff context")
            .unwrap();
        let accepted = current
            .request_agent_handoff(
                run.id,
                task,
                factory_types::HandoffRequest {
                    idempotency_key: "memory-handoff".into(),
                    to_profile_id: b.id.clone(),
                    expected_profile_revision: b.revision,
                    reason: "Continue with current memory".into(),
                },
            )
            .unwrap();
        assert_eq!(accepted.state, "waiting");
        assert_eq!(accepted.project_id, PROJECT);
        assert_eq!((accepted.run_id, accepted.task_id), (run.id, task));
        assert_eq!(accepted.from_session_id, Some(original.id));
        assert_eq!(accepted.from_attempt_id, original.attempt_id);
        assert_eq!(
            (accepted.target.id.as_str(), accepted.target.revision),
            (b.id.as_str(), b.revision)
        );
        std::fs::write(release.0, "authorized handoff recorded").unwrap();
        assert_eq!(handle.join().unwrap().unwrap(), WorkflowResult::Completed);
        (original, initial_usage, accepted)
    });
    let workers = db
        .list_agent_sessions(Some(run.id))
        .unwrap()
        .into_iter()
        .filter(|s| s.role == "worker")
        .collect::<Vec<_>>();
    assert_eq!(workers.len(), 2);
    assert_eq!(workers[0].id, original.id);
    assert_eq!(workers[0].agent, a.id);
    assert_eq!(workers[1].agent, b.id);
    assert_eq!(workers[1].task_id, Some(task));
    let final_usage = db.memory_usage(PROJECT, Some(original.id), None).unwrap();
    let original_usage = handoff_usage(&final_usage, original.id, &m.id, 1)
        .expect("ASF_QA_CHECKPOINT:core.handoff.original_usage");
    assert!(
        serde_json::to_value(original_usage).unwrap()
            == serde_json::to_value(initial_usage).unwrap(),
        "ASF_QA_CHECKPOINT:core.handoff.immutable_usage"
    );
    let replacement = workers[1].id;
    let replacement_usage = db.memory_usage(PROJECT, Some(replacement), None).unwrap();
    handoff_usage(&replacement_usage, replacement, &m.id, 2)
        .expect("ASF_QA_CHECKPOINT:core.handoff.replacement_usage");
    let completed = db.handoffs(run.id).unwrap();
    let [completed] = completed.as_slice() else {
        panic!("ASF_QA_CHECKPOINT:core.handoff.count")
    };
    assert_eq!(completed.id, accepted.id);
    assert_eq!(completed.replacement_session_id, Some(replacement));
    assert_eq!(completed.state, "completed");
}

#[test]
fn handoff_readiness_requires_owned_worker_and_committed_memory() {
    let owner = OriginalWorker {
        run_id: 1,
        task_id: 2,
        profile_id: "profile-a",
        memory_id: "original-memory",
    };
    let session = AgentSession {
        id: 3,
        run_id: Some(owner.run_id),
        task_id: Some(owner.task_id),
        attempt_id: Some(4),
        role: "worker".into(),
        operation: None,
        agent: owner.profile_id.into(),
        mode: factory_types::AgentSessionMode::Automated,
        command: String::new(),
        status: "running".into(),
        started_at: String::new(),
        finished_at: None,
        exit_code: None,
        duration_ms: None,
        stdout: None,
        stderr: None,
        policy_audit: None,
        output_meta: Some(factory_types::AgentOutputMetadata {
            process_id: Some(42),
            ..Default::default()
        }),
    };
    let attempt = TaskAttempt {
        id: 4,
        task_id: owner.task_id,
        attempt_number: 1,
        agent: owner.profile_id.into(),
        role: Some("worker".into()),
        operation: None,
        status: AttemptStatus::Running,
        started_at: String::new(),
        finished_at: None,
        worktree_path: String::new(),
        source_base: None,
        commit_sha: None,
        exit_code: None,
        error: None,
        evidence: None,
        review: None,
    };
    let original = MemoryReference {
        memory_id: owner.memory_id.into(),
        revision: 1,
        content_hash: String::new(),
    };
    let usage = MemoryUsage {
        id: 1,
        project_id: PROJECT.into(),
        agent_session_id: session.id,
        role: "worker".into(),
        settings_revision: 0,
        memory_generation: 1,
        memories: vec![
            MemoryReference {
                memory_id: "other-memory".into(),
                ..original.clone()
            },
            original.clone(),
        ],
        used_at: String::new(),
        context_hash: String::new(),
    };
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("worker.ready");
    let marker = "fresh-original";
    let ready = |worker: &AgentSession, attempt: &TaskAttempt, usages: &[MemoryUsage]| {
        owner
            .ready_usage(acknowledged_worker(&path, marker), worker, attempt, usages)
            .is_some()
    };
    let committed = std::slice::from_ref(&usage);
    assert!(
        !ready(&session, &attempt, committed),
        "running without acknowledgement"
    );
    for rejected in [
        "stale-original:42\n",
        "replacement-worker:42\n",
        "fresh-original:43\n",
        "fresh-original:xx\n",
    ] {
        std::fs::write(&path, rejected).unwrap();
        assert!(
            !ready(&session, &attempt, committed),
            "stale, unrelated or malformed acknowledgement"
        );
    }
    std::fs::write(&path, "fresh-original:42\n").unwrap();
    assert!(!ready(&session, &attempt, &[]), "no committed usage");
    for other_session in [
        AgentSession {
            run_id: Some(9),
            ..session.clone()
        },
        AgentSession {
            task_id: Some(9),
            ..session.clone()
        },
        AgentSession {
            attempt_id: Some(9),
            ..session.clone()
        },
        AgentSession {
            agent: "profile-b".into(),
            ..session.clone()
        },
    ] {
        assert!(
            !ready(&other_session, &attempt, committed),
            "unrelated worker session"
        );
    }
    let replacement_attempt = TaskAttempt {
        attempt_number: 2,
        ..attempt.clone()
    };
    assert!(
        !ready(&session, &replacement_attempt, committed),
        "replacement attempt"
    );
    for other_usage in [
        MemoryUsage {
            project_id: "other-project".into(),
            ..usage.clone()
        },
        MemoryUsage {
            agent_session_id: 9,
            ..usage.clone()
        },
        MemoryUsage {
            memories: vec![MemoryReference {
                memory_id: "other-memory".into(),
                ..original.clone()
            }],
            ..usage.clone()
        },
        MemoryUsage {
            memories: vec![MemoryReference {
                revision: 2,
                ..original
            }],
            ..usage.clone()
        },
    ] {
        assert!(
            !ready(&session, &attempt, &[other_usage]),
            "unrelated or wrong-revision usage"
        );
    }
    assert!(
        ready(&session, &attempt, committed),
        "owned worker with committed revision 1"
    );
}

#[test]
fn automatic_completion_extracts_once_without_corrupting_mission_on_provider_refusal() {
    if !in_fixture_process(&[]) {
        return;
    }
    for quota in [false, true] {
        let (dir, context, old) = fixture();
        drop(old);
        if quota {
            let mut config = Config::load(dir.path()).unwrap();
            let planner = config.agents.get_mut("planner").unwrap();
            planner.kind = Some(factory_agent::AgentKind::Codex);
            planner
                .env
                .insert("ASF_TEST_MEMORY_QUOTA".into(), "1".into());
            config.write_atomic(dir.path()).unwrap();
        }
        let f = Factory::open_with_execution(dir.path(), context).unwrap();
        let mut settings = f.project_memory().unwrap().settings().unwrap();
        settings.extraction_mode = ExtractionMode::Review;
        f.project_memory()
            .unwrap()
            .save_settings(&settings)
            .unwrap();
        let run = f
            .begin_run("Implement database repository adapter", None)
            .unwrap();
        let cancel = AtomicBool::new(false);
        f.plan_run(run.id, &cancel).unwrap();
        f.prepare_start(run.id).unwrap();
        assert_eq!(
            f.execute_active_run(run.id, &cancel).unwrap(),
            WorkflowResult::Completed
        );
        let db = database(dir.path());
        let extractions = db.memory_extractions(PROJECT).unwrap();
        assert_eq!(extractions.len(), 1);
        assert_eq!(
            extractions[0].state,
            if quota { "failed" } else { "completed" }
        );
        if quota {
            assert!(extractions[0]
                .error
                .as_deref()
                .unwrap()
                .starts_with("PROVIDER_USAGE_LIMIT"));
        } else {
            assert_eq!(db.memory_candidates(PROJECT, None).unwrap().0.len(), 1);
        }
        let sessions = db.list_agent_sessions(Some(run.id)).unwrap();
        assert_eq!(sessions.iter().filter(|s| s.role == "planner").count(), 2);
        let repeated = f
            .extract_project_memory(
                &[MemorySource {
                    project_id: PROJECT.into(),
                    reference: MemorySourceRef::IntegrationCommit {
                        run_id: run.id,
                        commit_sha: db.get_run_integration(run.id).unwrap().unwrap(),
                    },
                }],
                &cancel,
            )
            .unwrap();
        assert_eq!(repeated["state"], "already_recorded");
        assert_eq!(db.list_agent_sessions(None).unwrap().len(), sessions.len());
        assert_eq!(
            db.get_run(run.id).unwrap().unwrap().status,
            factory_types::RunStatus::Completed
        );
    }
}

#[test]
fn extractor_cannot_receive_file_evidence_outside_its_resolved_read_policy() {
    if !in_fixture_process(&[]) {
        return;
    }
    // Use separate fresh fixtures and preserve both variants' observations.
    // Resuming the first panic keeps a failing assertion fatal to the test.
    let results = [false, true]
        .map(|variant| std::panic::catch_unwind(|| check_extractor_read_policy(variant)));
    for result in results {
        if let Err(failed) = result {
            std::panic::resume_unwind(failed);
        }
    }
}

fn check_extractor_read_policy(profile_restriction: bool) {
    let group = if profile_restriction {
        "profile"
    } else {
        "role"
    };
    let (dir, context, old) = fixture();
    flag(group, "fixture_ready", true);
    drop(old);
    std::fs::write(
        dir.path().join("PUBLIC.md"),
        "Public database adapter testing convention.",
    )
    .unwrap();
    let restriction = factory_policy::FilesystemPolicy {
        read: vec!["PUBLIC.md".into()],
        write: vec![],
        deny_write: vec![],
    };
    if !profile_restriction {
        let mut config = Config::load(dir.path()).unwrap();
        config
            .policies
            .roles
            .entry("planner".into())
            .or_default()
            .filesystem = Some(restriction.clone());
        config.write_atomic(dir.path()).unwrap();
    }
    if profile_restriction {
        let f = Factory::open_with_execution(dir.path(), context.clone()).unwrap();
        f.save_agent_profile(
            None,
            None,
            factory_types::AgentProfileInput {
                name: "Limited extractor".into(),
                description: String::new(),
                provider_adapter_id: "planner".into(),
                model_id: None,
                reasoning_effort: None,
                roles: vec!["planner".into()],
                instructions: String::new(),
                permissions: factory_policy::PolicyScope {
                    filesystem: Some(restriction),
                    ..Default::default()
                },
                max_concurrency: 1,
                timeout_secs: 30,
                enabled: true,
                automatic_delegation: true,
                preferred: true,
            },
        )
        .unwrap();
    }
    let f = Factory::open_with_execution(dir.path(), context).unwrap();
    configure_review(&f, group);
    let root = factory_files_source_root(&f, dir.path());
    let denied = MemorySource {
        project_id: PROJECT.into(),
        reference: MemorySourceRef::RepositoryFile {
            root_id: root.clone(),
            path: "ARCHITECTURE.md".into(),
            revision: None,
        },
    };
    source_probe(&f, group, "denied_source_resolved", &denied);
    let denied = f.extract_project_memory(&[denied], &AtomicBool::new(false));
    outcome(group, "denied_outcome", &denied);
    let db = database(dir.path());
    let sessions = db.list_agent_sessions(None).unwrap();
    let extractions = db.memory_extractions(PROJECT).unwrap();
    evidence(group, "denied_sessions", sessions.len());
    flag(
        group,
        "denied_process",
        sessions.iter().any(|session| {
            session
                .output_meta
                .as_ref()
                .and_then(|meta| meta.process_id)
                .is_some()
        }),
    );
    flag(
        group,
        "denied_failed_record",
        extractions.first().is_some_and(|row| row.state == "failed"),
    );
    let candidates = db.memory_candidates(PROJECT, None).unwrap().0;
    evidence(group, "denied_candidates", candidates.len());
    assert!(
        matches!(denied, Err(FactoryError::Memory(MemoryError::Policy))),
        "ASF_QA_CHECKPOINT:core.{group}.denial"
    );
    assert_eq!(sessions.len(), 1, "ASF_QA_CHECKPOINT:core.{group}.session");
    assert_eq!(
        sessions[0].status, "failed",
        "ASF_QA_CHECKPOINT:core.{group}.session"
    );
    assert!(
        sessions[0]
            .output_meta
            .as_ref()
            .and_then(|m| m.process_id)
            .is_none(),
        "ASF_QA_CHECKPOINT:core.{group}.process"
    );
    assert!(
        sessions[0].stdout.as_deref().unwrap_or("").is_empty(),
        "ASF_QA_CHECKPOINT:core.{group}.process"
    );
    assert_eq!(
        extractions[0].state, "failed",
        "ASF_QA_CHECKPOINT:core.{group}.recorded"
    );
    flag(
        group,
        "denied_link",
        extractions[0].agent_session_id == Some(sessions[0].id),
    );
    assert_eq!(
        extractions[0].agent_session_id,
        Some(sessions[0].id),
        "ASF_QA_CHECKPOINT:core.{group}.link"
    );
    assert!(
        candidates.is_empty(),
        "ASF_QA_CHECKPOINT:core.{group}.candidates"
    );
    let allowed = MemorySource {
        project_id: PROJECT.into(),
        reference: MemorySourceRef::RepositoryFile {
            root_id: root,
            path: "PUBLIC.md".into(),
            revision: None,
        },
    };
    source_probe(&f, group, "allowed_source_resolved", &allowed);
    let allowed = f.extract_project_memory(&[allowed], &AtomicBool::new(false));
    outcome(group, "allowed_outcome", &allowed);
    assert!(allowed.is_ok(), "ASF_QA_CHECKPOINT:core.{group}.allowed");
    let successes = db
        .list_agent_sessions(None)
        .unwrap()
        .iter()
        .filter(|s| s.status == "success")
        .count();
    evidence(group, "successful_sessions", successes);
    assert_eq!(successes, 1, "ASF_QA_CHECKPOINT:core.{group}.success");
}

#[test]
fn explicit_synthetic_credentials_keep_core_extraction_closed() {
    if !in_fixture_process(&[
        ("ASF_FIXTURE_SOURCE_TEST_TOKEN", "repository_file"),
        ("ASF_FIXTURE_CONTENT_TEST_TOKEN", "QUOTA_CODEX_FIXTURE"),
    ]) {
        return;
    }
    let (dir, _context, f) = fixture();
    configure_review(&f, "screening");
    let source = MemorySource {
        project_id: PROJECT.into(),
        reference: MemorySourceRef::RepositoryFile {
            root_id: factory_files_source_root(&f, dir.path()),
            path: "ARCHITECTURE.md".into(),
            revision: None,
        },
    };
    for (label, text, field) in [
        (
            "content_rejected",
            "QUOTA_CODEX_FIXTURE",
            SourceScreenField::RepositoryContent,
        ),
        (
            "metadata_rejected",
            "Ordinary fixture text.",
            SourceScreenField::Metadata,
        ),
    ] {
        std::fs::write(dir.path().join("ARCHITECTURE.md"), text).unwrap();
        let screened =
            f.extract_project_memory(std::slice::from_ref(&source), &AtomicBool::new(false));
        assert!(
            matches!(
                screened,
                Err(FactoryError::Memory(MemoryError::SensitiveSource(screen)))
                if screen.field == field && screen.registered_value && screen.environment
            ),
            "ASF_QA_CHECKPOINT:core.screening.rejection"
        );
        flag("screening", label, true);
    }
    let db = database(dir.path());
    assert!(
        db.list_agent_sessions(None).unwrap().is_empty(),
        "ASF_QA_CHECKPOINT:core.screening.no_invocation"
    );
    assert!(
        db.memory_extractions(PROJECT).unwrap().is_empty(),
        "ASF_QA_CHECKPOINT:core.screening.no_invocation"
    );
    flag("screening", "no_invocation", true);
}
