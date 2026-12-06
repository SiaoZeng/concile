PRAGMA foreign_keys=OFF;
BEGIN TRANSACTION;
CREATE TABLE rooms (
    room_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    workspace_path TEXT NOT NULL DEFAULT '',
    conversation_id TEXT NOT NULL DEFAULT '',
    active_seats_json TEXT NOT NULL DEFAULT '["antigravity","codex","hermes"]',
    seat_configs_json TEXT NOT NULL DEFAULT '[]',
    layout TEXT NOT NULL DEFAULT 'stream',
    default_access_mode TEXT NOT NULL DEFAULT 'full-access',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
, pinned INTEGER NOT NULL DEFAULT 0, unread INTEGER NOT NULL DEFAULT 0, archived INTEGER NOT NULL DEFAULT 0, parent_room_id TEXT NOT NULL DEFAULT '', parent_event_seq INTEGER NOT NULL DEFAULT 0, worktree_enabled INTEGER NOT NULL DEFAULT 0, primary_writer TEXT NOT NULL DEFAULT '', extra_dirs_json TEXT NOT NULL DEFAULT '[]', serial_writers INTEGER NOT NULL DEFAULT 0, mcp_profile TEXT NOT NULL DEFAULT 'lean', auto_mode TEXT NOT NULL DEFAULT 'off', auto_max_rounds INTEGER NOT NULL DEFAULT 12, auto_compact INTEGER NOT NULL DEFAULT 1);
INSERT INTO rooms VALUES('room_50924b12','Fixture Room A','/tmp/concile-fixture/workspace','','["antigravity", "codex", "hermes"]','[{"handle": "antigravity", "label": "Antigravity", "provider": "antigravity", "model": "gemini-4-neon", "effort": "medium", "access_mode": "turbo", "profile": "", "enabled": true}, {"handle": "codex", "label": "ChatGPT / Codex", "provider": "codex", "model": "gpt-6.2-sol", "effort": "medium", "access_mode": "full-access", "profile": "", "enabled": true}, {"handle": "claude", "label": "Claude Code", "provider": "claude", "model": "opus", "effort": "medium", "access_mode": "full-access", "profile": "", "enabled": false}, {"handle": "hermes", "label": "Hermes", "provider": "hermes", "model": "", "effort": "medium", "access_mode": "full-access", "profile": "default", "enabled": true}]','stream','full-access',1796570768.6565321,1796570768.6573801,0,0,0,'',0,0,'','[]',0,'lean','off',12,1);
INSERT INTO rooms VALUES('room_e4693d69','Fixture Room B','/tmp/concile-fixture/workspace','','["antigravity", "codex", "hermes"]','[{"handle": "antigravity", "label": "Antigravity", "provider": "antigravity", "model": "gemini-4-neon", "effort": "medium", "access_mode": "read-only", "profile": "", "enabled": true}, {"handle": "codex", "label": "ChatGPT / Codex", "provider": "codex", "model": "gpt-6.2-sol", "effort": "medium", "access_mode": "read-only", "profile": "", "enabled": true}, {"handle": "claude", "label": "Claude Code", "provider": "claude", "model": "opus", "effort": "medium", "access_mode": "read-only", "profile": "", "enabled": false}, {"handle": "hermes", "label": "Hermes", "provider": "hermes", "model": "", "effort": "medium", "access_mode": "read-only", "profile": "default", "enabled": true}]','stream','read-only',1796570768.656662,1796570768.657567,0,0,0,'',0,0,'','[]',0,'lean','off',12,1);
INSERT INTO rooms VALUES('room_7cadbc4a','Fixture Fork','/tmp/concile-fixture/workspace','','["antigravity", "codex", "hermes"]','[{"handle": "antigravity", "label": "Antigravity", "provider": "antigravity", "model": "gemini-4-neon", "effort": "medium", "access_mode": "turbo", "plan_mode": false, "profile": "", "enabled": true}, {"handle": "codex", "label": "ChatGPT / Codex", "provider": "codex", "model": "gpt-6.2-sol", "effort": "medium", "access_mode": "full-access", "plan_mode": false, "profile": "", "enabled": true}, {"handle": "claude", "label": "Claude Code", "provider": "claude", "model": "opus", "effort": "medium", "access_mode": "full-access", "plan_mode": false, "profile": "", "enabled": false}, {"handle": "hermes", "label": "Hermes", "provider": "hermes", "model": "", "effort": "medium", "access_mode": "full-access", "plan_mode": false, "profile": "default", "enabled": true}]','stream','full-access',1796570768.656805,1796570768.656805,0,0,0,'room_50924b12',0,0,'','[]',0,'lean','off',12,1);
INSERT INTO rooms VALUES('room_aa9c3ff9','Fixture Autopilot','/tmp/concile-fixture/workspace','','["antigravity", "codex", "hermes"]','[{"handle": "antigravity", "label": "Antigravity", "provider": "antigravity", "model": "gemini-4-neon", "effort": "medium", "access_mode": "turbo", "profile": "", "enabled": true}, {"handle": "codex", "label": "ChatGPT / Codex", "provider": "codex", "model": "gpt-6.2-sol", "effort": "medium", "access_mode": "full-access", "profile": "", "enabled": true}, {"handle": "claude", "label": "Claude Code", "provider": "claude", "model": "opus", "effort": "medium", "access_mode": "full-access", "profile": "", "enabled": false}, {"handle": "hermes", "label": "Hermes", "provider": "hermes", "model": "", "effort": "medium", "access_mode": "full-access", "profile": "default", "enabled": true}]','stream','turbo',1796570768.6570299,1796570768.6570299,0,0,0,'',0,0,'','[]',0,'lean','consensus',20,0);
INSERT INTO rooms VALUES('room_dflt0001','Fixture Default Room','','','["antigravity","codex","hermes"]','[]','stream','full-access',1796570768.660233,1796570768.660233,0,0,0,'',0,0,'','[]',0,'lean','off',12,1);
CREATE TABLE events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT UNIQUE NOT NULL,
    room_id TEXT NOT NULL,
    round_id TEXT NOT NULL DEFAULT '',
    author_seat TEXT NOT NULL,
    kind TEXT NOT NULL,
    target_seats_json TEXT NOT NULL DEFAULT '[]',
    content TEXT NOT NULL,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    FOREIGN KEY(room_id) REFERENCES rooms(room_id) ON DELETE CASCADE
);
INSERT INTO events VALUES(1,'evt_fe8447c222','room_50924b12','rnd_1','user','question','[]','Synthetic question?','{"fixture":1}',1796570768.657208);
INSERT INTO events VALUES(2,'evt_c182264b09','room_50924b12','rnd_1','codex','proposal','[]','Synthetic answer.','{"provider": "codex", "usage": {"tokens": 12}}',1796570768.6573801);
INSERT INTO events VALUES(3,'evt_dd5b53a92a','room_e4693d69','rnd_2','user','question','[]','Zweite Frage äöü 你好','{}',1796570768.657567);
CREATE TABLE rewind_bases (
    seq INTEGER PRIMARY KEY REFERENCES events(seq) ON DELETE CASCADE,
    workspace_path TEXT NOT NULL,
    base_head TEXT NOT NULL
);
INSERT INTO rewind_bases VALUES(1,'/tmp/concile-fixture/workspace','0000000000000000000000000000000000000000');
CREATE TABLE room_worktree_bindings (
    room_id TEXT NOT NULL REFERENCES rooms(room_id) ON DELETE CASCADE,
    seat_handle TEXT NOT NULL,
    worktree_path TEXT NOT NULL,
    PRIMARY KEY (room_id, seat_handle)
);
CREATE TABLE seat_sessions (
    room_id TEXT NOT NULL,
    seat_handle TEXT NOT NULL,
    external_thread_id TEXT NOT NULL DEFAULT '',
    transport TEXT NOT NULL DEFAULT '',
    last_projected_seq INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL, parent_thread_id TEXT NOT NULL DEFAULT '', worktree_path TEXT NOT NULL DEFAULT '', last_usage_json TEXT NOT NULL DEFAULT '{}', delivered_seqs_json TEXT NOT NULL DEFAULT '[]',
    PRIMARY KEY(room_id, seat_handle),
    FOREIGN KEY(room_id) REFERENCES rooms(room_id) ON DELETE CASCADE
);
INSERT INTO seat_sessions VALUES('room_50924b12','codex','thread_fixture','app-server',2,1796570768.660233,'','/tmp/concile-fixture/worktrees/codex','{}','[]');
INSERT INTO seat_sessions VALUES('room_e4693d69','claude','','',0,1796570768.660233,'','','{}','[]');
CREATE TABLE runs (
    run_id TEXT PRIMARY KEY,
    room_id TEXT NOT NULL,
    round_id TEXT NOT NULL DEFAULT '',
    mode TEXT NOT NULL,
    status TEXT NOT NULL,
    prompt_preview TEXT NOT NULL DEFAULT '',
    seat_states_json TEXT NOT NULL DEFAULT '{}',
    dissent_json TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    completed_at REAL, owner_pid INTEGER NOT NULL DEFAULT 0, cancel_requested INTEGER NOT NULL DEFAULT 0, cancel_seats_json TEXT NOT NULL DEFAULT '[]', attempt_id TEXT NOT NULL DEFAULT '', goal_id TEXT NOT NULL DEFAULT '',
    FOREIGN KEY(room_id) REFERENCES rooms(room_id) ON DELETE CASCADE
);
INSERT INTO runs VALUES('run_930a014a87','room_50924b12','rnd_r0','chat','completed','synthetic prompt 0','{"antigravity": {"status": "queued", "provider": "antigravity", "label": "Antigravity", "model": "gemini-4-neon", "effort": "medium", "access_mode": "turbo", "partial_text": "", "partial_thinking": "", "activity": "", "transport": "", "thread_id": "", "event_id": "", "error": "", "duration_ms": 0, "updated_at": 1796570768.657621}, "codex": {"status": "queued", "provider": "codex", "label": "ChatGPT / Codex", "model": "gpt-6.2-sol", "effort": "medium", "access_mode": "full-access", "partial_text": "", "partial_thinking": "", "activity": "", "transport": "", "thread_id": "", "event_id": "", "error": "", "duration_ms": 0, "updated_at": 1796570768.657621}}','{"detected": false, "notes": []}',1796570768.6576209,1796570768.660233,59453,0,'[]','','');
INSERT INTO runs VALUES('run_80efd1fe5a','room_50924b12','rnd_r1','chat','partial_error','synthetic prompt 1','{"antigravity": {"status": "queued", "provider": "antigravity", "label": "Antigravity", "model": "gemini-4-neon", "effort": "medium", "access_mode": "turbo", "partial_text": "", "partial_thinking": "", "activity": "", "transport": "", "thread_id": "", "event_id": "", "error": "", "duration_ms": 0, "updated_at": 1796570768.65771}, "codex": {"status": "queued", "provider": "codex", "label": "ChatGPT / Codex", "model": "gpt-6.2-sol", "effort": "medium", "access_mode": "full-access", "partial_text": "", "partial_thinking": "", "activity": "", "transport": "", "thread_id": "", "event_id": "", "error": "", "duration_ms": 0, "updated_at": 1796570768.65771}}','{"detected": false, "notes": []}',1796570768.6577101,1796570768.660233,59453,0,'[]','','');
INSERT INTO runs VALUES('run_2c8db76eb3','room_50924b12','rnd_r2','chat','error','synthetic prompt 2','{"antigravity": {"status": "queued", "provider": "antigravity", "label": "Antigravity", "model": "gemini-4-neon", "effort": "medium", "access_mode": "turbo", "partial_text": "", "partial_thinking": "", "activity": "", "transport": "", "thread_id": "", "event_id": "", "error": "", "duration_ms": 0, "updated_at": 1796570768.6577668}, "codex": {"status": "queued", "provider": "codex", "label": "ChatGPT / Codex", "model": "gpt-6.2-sol", "effort": "medium", "access_mode": "full-access", "partial_text": "", "partial_thinking": "", "activity": "", "transport": "", "thread_id": "", "event_id": "", "error": "", "duration_ms": 0, "updated_at": 1796570768.6577668}}','{"detected": false, "notes": []}',1796570768.6577668,1796570768.660233,59453,0,'[]','','');
INSERT INTO runs VALUES('run_4ca778445c','room_50924b12','rnd_r3','chat','cancelled','synthetic prompt 3','{"antigravity": {"status": "queued", "provider": "antigravity", "label": "Antigravity", "model": "gemini-4-neon", "effort": "medium", "access_mode": "turbo", "partial_text": "", "partial_thinking": "", "activity": "", "transport": "", "thread_id": "", "event_id": "", "error": "", "duration_ms": 0, "updated_at": 1796570768.65782}, "codex": {"status": "queued", "provider": "codex", "label": "ChatGPT / Codex", "model": "gpt-6.2-sol", "effort": "medium", "access_mode": "full-access", "partial_text": "", "partial_thinking": "", "activity": "", "transport": "", "thread_id": "", "event_id": "", "error": "", "duration_ms": 0, "updated_at": 1796570768.65782}}','{"detected": false, "notes": []}',1796570768.65782,1796570768.660233,59453,0,'[]','','');
INSERT INTO runs VALUES('run_bbaa5fba8c','room_50924b12','rnd_r4','chat','interrupted','synthetic prompt 4','{"antigravity": {"status": "queued", "provider": "antigravity", "label": "Antigravity", "model": "gemini-4-neon", "effort": "medium", "access_mode": "turbo", "partial_text": "", "partial_thinking": "", "activity": "", "transport": "", "thread_id": "", "event_id": "", "error": "", "duration_ms": 0, "updated_at": 1796570768.657871}, "codex": {"status": "queued", "provider": "codex", "label": "ChatGPT / Codex", "model": "gpt-6.2-sol", "effort": "medium", "access_mode": "full-access", "partial_text": "", "partial_thinking": "", "activity": "", "transport": "", "thread_id": "", "event_id": "", "error": "", "duration_ms": 0, "updated_at": 1796570768.657871}}','{"detected": false, "notes": []}',1796570768.657871,1796570768.660233,59453,0,'[]','','');
CREATE TABLE meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at REAL NOT NULL
);
INSERT INTO meta VALUES('ui_locale','de',1796570768.6563962);
CREATE TABLE goals (
    goal_id TEXT PRIMARY KEY,
    room_id TEXT NOT NULL,
    seat_handle TEXT NOT NULL,
    provider TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1,
    objective TEXT NOT NULL,
    acceptance_criteria TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    provider_goal_id TEXT NOT NULL DEFAULT '',
    external_thread_id TEXT NOT NULL DEFAULT '',
    budget_tokens INTEGER,
    budget_usd REAL,
    budget_seconds INTEGER,
    used_tokens INTEGER NOT NULL DEFAULT 0,
    used_usd REAL NOT NULL DEFAULT 0.0,
    used_seconds INTEGER NOT NULL DEFAULT 0,
    checkpoint_json TEXT NOT NULL DEFAULT '{}',
    last_reconcile_json TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    completed_at REAL, provider_goal_created_at INTEGER, objective_sha256 TEXT NOT NULL DEFAULT '',
    FOREIGN KEY(room_id) REFERENCES rooms(room_id) ON DELETE CASCADE
);
INSERT INTO goals VALUES('goal_a49053a7a4','room_50924b12','codex','codex',1,'Synthetic goal','Tests pass','active','','',1000,NULL,NULL,0,0.0,0,'{}','{}',1796570768.6579251,1796570768.6579251,NULL,NULL,'');
CREATE TABLE goal_attempts (
    attempt_id TEXT PRIMARY KEY,
    goal_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    seat_handle TEXT NOT NULL,
    external_thread_id TEXT NOT NULL DEFAULT '',
    external_turn_id TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    interrupt_reason TEXT NOT NULL DEFAULT '',
    workspace_anchor_before_json TEXT NOT NULL DEFAULT '{}',
    workspace_anchor_after_json TEXT NOT NULL DEFAULT '{}',
    external_effects_json TEXT NOT NULL DEFAULT '{}',
    partial_event_id TEXT NOT NULL DEFAULT '',
    tokens_delta INTEGER NOT NULL DEFAULT 0,
    cost_usd_delta REAL NOT NULL DEFAULT 0.0,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    started_at REAL NOT NULL,
    ended_at REAL,
    FOREIGN KEY(goal_id) REFERENCES goals(goal_id) ON DELETE CASCADE
);
INSERT INTO goal_attempts VALUES('att_12db12db3b','goal_a49053a7a4','run_930a014a87','codex','thread_fixture','','completed','','{}','{}','{}','',0,0.0,0,1796570768.657999,1796570768.660233);
CREATE TABLE seat_leases (
    lease_key TEXT PRIMARY KEY,
    room_id TEXT NOT NULL,
    seat_handle TEXT NOT NULL,
    external_thread_id TEXT NOT NULL DEFAULT '',
    owner_id TEXT NOT NULL,
    owner_pid INTEGER NOT NULL,
    generation INTEGER NOT NULL,
    run_id TEXT NOT NULL DEFAULT '',
    attempt_id TEXT NOT NULL DEFAULT '',
    acquired_at REAL NOT NULL,
    heartbeat_at REAL NOT NULL,
    expires_at REAL NOT NULL
);
INSERT INTO seat_leases VALUES('seat:fixture','room_50924b12','codex','thread_fixture','owner_fixture',4242,3,'run_930a014a87','att_12db12db3b',1796570768.660233,1796570768.660233,1796570828.660233);
CREATE TABLE request_dedup (
    client_request_id TEXT PRIMARY KEY,
    scope_room_id TEXT NOT NULL,
    action TEXT NOT NULL,
    payload_sha256 TEXT NOT NULL,
    status TEXT NOT NULL,
    attempt_id TEXT NOT NULL DEFAULT '',
    run_id TEXT NOT NULL DEFAULT '',
    result_json TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
INSERT INTO request_dedup VALUES('req_fixture_ok','room_50924b12','send','b2c6fa432c7431184bb3a2e6a832348f92d09418f9dafb8f08bca2d429282ce2','completed','','run_930a014a87','{"status": "completed"}',1796570768.6582379,1796570768.6582952);
INSERT INTO request_dedup VALUES('req_fixture_legacy','room_50924b12','send','abababababababababababababababababababababababababababababababab','outcome_unknown','','','{"error": "Choose a primary writer or provision per-seat worktrees before dispatching multiple writers."}',1796570768.660233,1796570768.660233);
INSERT INTO request_dedup VALUES('req_fixture_other','room_50924b12','send','abababababababababababababababababababababababababababababababab','outcome_unknown','','','{"error": "Other error."}',1796570768.660233,1796570768.660233);
CREATE TABLE pending_interactions (
    interaction_id TEXT PRIMARY KEY,
    room_id TEXT NOT NULL,
    run_id TEXT NOT NULL DEFAULT '',
    goal_id TEXT NOT NULL DEFAULT '',
    seat_handle TEXT NOT NULL,
    external_turn_id TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL,
    provider_request_id TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL,
    scope_json TEXT NOT NULL,
    status TEXT NOT NULL,
    response_json TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    resolved_at REAL,
    expires_at REAL,
    FOREIGN KEY(room_id) REFERENCES rooms(room_id) ON DELETE CASCADE
);
INSERT INTO pending_interactions VALUES('int_fixture_api','room_50924b12','run_80efd1fe5a','','codex','','approval','','{"command": "synthetic"}','{"cwd": "/tmp/concile-fixture/workspace"}','pending','{}',1796570768.658339,NULL,1796574368.658339);
INSERT INTO pending_interactions VALUES('int_fixture_approval','room_50924b12','run_930a014a87','goal_a49053a7a4','codex','','approval','','{}','{}','pending','{}',1796570768.660233,NULL,1796574368.660233);
INSERT INTO pending_interactions VALUES('int_fixture_handover','room_50924b12','run_930a014a87','goal_a49053a7a4','codex','','handover_confirm','','{}','{}','pending','{}',1796570768.660233,NULL,1796574368.660233);
INSERT INTO pending_interactions VALUES('int_fixture_current','room_50924b12','run_930a014a87','goal_a49053a7a4','codex','','handover_confirm','','{}','{}','pending','{}',1796570768.660233,NULL,1796574368.660233);
CREATE TABLE schedules (
    schedule_id TEXT PRIMARY KEY,
    room_id TEXT NOT NULL,
    seat_handle TEXT NOT NULL,
    kind TEXT NOT NULL,
    expr TEXT NOT NULL,
    prompt TEXT NOT NULL,
    budget_json TEXT NOT NULL DEFAULT '{}',
    missed_policy TEXT NOT NULL DEFAULT 'coalesce_one',
    status TEXT NOT NULL,
    next_run_at REAL,
    last_run_id TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    FOREIGN KEY(room_id) REFERENCES rooms(room_id) ON DELETE CASCADE
);
INSERT INTO schedules VALUES('sch_fixture_cron','room_7cadbc4a','codex','cron','0 9 * * *','Synthetic scheduled prompt','{"execution_owner": "concile"}','coalesce_one','active',1796634000.0,'',1796570768.658546);
INSERT INTO schedules VALUES('sch_fixture_paused','room_7cadbc4a','codex','cron','30 7 * * 1','Synthetic paused prompt','{"max_tokens": 500, "execution_owner": "concile"}','coalesce_one','paused',1796628600.0,'',1796570768.6588349);
CREATE TABLE workflows (
        workflow_id TEXT PRIMARY KEY,
        room_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        objective TEXT NOT NULL,
        acceptance_criteria TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL,
        current_step_index INTEGER NOT NULL DEFAULT 0,
        steps_json TEXT NOT NULL DEFAULT '[]',
        artifacts_json TEXT NOT NULL DEFAULT '{}',
        verifier_seat TEXT NOT NULL DEFAULT '',
        verifier_budget_json TEXT NOT NULL DEFAULT '{}',
        verifier_result_json TEXT NOT NULL DEFAULT '{}',
        builder_seat TEXT NOT NULL DEFAULT '',
        revision INTEGER NOT NULL DEFAULT 1,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL, driver_run_id TEXT NOT NULL DEFAULT '',
        FOREIGN KEY(room_id) REFERENCES rooms(room_id) ON DELETE CASCADE
    );
INSERT INTO workflows VALUES('wf_11c10eda09','room_50924b12','review','Synthetic review objective','No findings','needs_handover',0,'[{"index": 0, "name": "inspect", "title": "Inspect diff, invariants, and affected surfaces", "role": "builder", "seat": "codex", "status": "pending", "required_schema": [], "output": null, "partial_output": null, "error": "", "attempts": 0, "started_at": null, "completed_at": null}, {"index": 1, "name": "audit", "title": "Check edge cases, regressions, and test coverage", "role": "builder", "seat": "codex", "status": "pending", "required_schema": [], "output": null, "partial_output": null, "error": "", "attempts": 0, "started_at": null, "completed_at": null}, {"index": 2, "name": "report", "title": "Produce evidence-backed review findings", "role": "builder", "seat": "codex", "status": "pending", "required_schema": [], "output": null, "partial_output": null, "error": "", "attempts": 0, "started_at": null, "completed_at": null}]','{"handovers": {"int_fixture_handover": {"target_seat": "claude", "_staged_workspace_payload": {"diff": "synthetic"}}}}','claude','{"max_tokens": null, "max_usd": null, "max_seconds": 300.0, "used_tokens": 0, "used_usd": 0.0, "used_seconds": 0.0}','{}','codex',1,1796570768.658423,1796570768.658423,'run_930a014a87');
CREATE TABLE workflow_handovers (
        interaction_id TEXT PRIMARY KEY REFERENCES pending_interactions(interaction_id) ON DELETE CASCADE,
        workspace_payload TEXT NOT NULL
    );
INSERT INTO workflow_handovers VALUES('int_fixture_current','{"diff": "already split"}');
PRAGMA writable_schema=ON;
CREATE TABLE IF NOT EXISTS sqlite_sequence(name,seq);
DELETE FROM sqlite_sequence;
INSERT INTO sqlite_sequence VALUES('events',3);
CREATE INDEX idx_events_room_seq
    ON events(room_id, seq);
CREATE INDEX idx_runs_room_created
    ON runs(room_id, created_at DESC);
CREATE INDEX idx_goals_room_status
    ON goals(room_id, status, updated_at DESC);
CREATE INDEX idx_goal_attempts_goal_started
    ON goal_attempts(goal_id, started_at DESC);
CREATE INDEX idx_request_dedup_status_updated
    ON request_dedup(status, updated_at);
CREATE INDEX idx_pending_interactions_room_status
    ON pending_interactions(room_id, status, created_at DESC);
CREATE INDEX idx_runs_running ON runs(room_id) WHERE status = 'running';
CREATE INDEX idx_runs_room_created_id ON runs(room_id, created_at DESC, run_id);
CREATE INDEX idx_schedules_status_next ON schedules(status, next_run_at);
CREATE INDEX idx_schedules_room_created_id ON schedules(room_id, created_at ASC, schedule_id);
CREATE INDEX idx_rooms_list ON rooms(archived ASC, pinned DESC, updated_at DESC);
CREATE INDEX idx_pending_interactions_pending_exp ON pending_interactions(expires_at) WHERE status = 'pending';
CREATE INDEX idx_goals_room_updated_id ON goals(room_id, updated_at DESC, goal_id);
CREATE INDEX idx_seat_leases_room ON seat_leases(room_id);
CREATE INDEX idx_request_dedup_run_all ON request_dedup(run_id);
CREATE INDEX idx_workflows_room_status
        ON workflows(room_id, status, updated_at DESC)
    ;
CREATE INDEX idx_workflows_room_updated
        ON workflows(room_id, updated_at DESC, workflow_id)
    ;
PRAGMA writable_schema=OFF;
COMMIT;
