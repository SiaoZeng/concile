import type { StreamingMarkdownView } from './markdown';

export type ProviderId = 'antigravity' | 'codex' | 'claude' | 'hermes' | 'opencode' | 'pi' | 'acp' | 'hermes_acp';

export const ALL_PROVIDERS: readonly ProviderId[] = [
  'antigravity',
  'codex',
  'claude',
  'hermes',
  'opencode',
  'pi',
  'acp',
  'hermes_acp',
] as const;

export interface SeatConfig {
  handle: string;
  label: string;
  provider: ProviderId;
  model: string;
  effort: string;
  access_mode: string;
  plan_mode?: boolean;
  profile: string;
  hermes_provider?: string;
  custom_handle?: boolean;
  /** Provider instance the seat runs on; missing = the default instance of `provider`. */
  instance?: string;
  enabled: boolean;
}

/** Env overlay entry of a provider instance: a literal `value` (non-secret names only) or a secret `ref`. */
export interface InstanceEnvEntry {
  name: string;
  value?: string;
  ref?: string;
}

/** A listed env entry: `redacted` marks a legacy stored value that looks like a secret (shown without it). */
export interface PublicEnvEntry extends InstanceEnvEntry {
  redacted?: boolean;
}

/**
 * One provider instance of the catalog (`providerInstances`, `list_provider_instances`) in any state; never
 * carries a secret value. `reason_code` names why it is unavailable (`instance.reason.<code>`), `reason` is the
 * server's English detail; `models` lists a non-default instance's models (`models_reason_code` on failure).
 */
export interface ProviderInstance {
  instance_id: string;
  driver: string;
  label: string;
  enabled: boolean;
  default: boolean;
  available: boolean;
  reason_code?: string;
  reason?: string;
  config?: Record<string, any>;
  env?: PublicEnvEntry[];
  models?: ModelEntry[];
  models_reason_code?: string;
  models_reason?: string;
}

/** One field of a driver's config schema (`concile/providers/drivers.py` `ConfigField`). */
export type DriverFieldKind = 'text' | 'url' | 'ref' | 'select' | 'lines' | 'headers' | 'bool' | 'int' | 'context';
export interface DriverConfigField {
  name: string;
  kind: DriverFieldKind;
  required?: boolean;
  enum?: string[];
  label_key?: string;
  help_key?: string;
  default?: any;
}

/** Catalog `providerDrivers` entry (`DriverSpec.describe`): what the instance editor renders. */
export interface DriverDescriptor {
  driver: string;
  label: string;
  multi_instance: boolean;
  env_overlay: boolean;
  fields: DriverConfigField[];
}

/** `concile_app_dispatch` arguments of `instance_action` (schema: `concile/mcp_protocol.py`). */
export interface InstanceActionArgs {
  subaction: 'list' | 'save' | 'delete' | 'enable';
  instance_id?: string;
  driver?: string;
  label?: string;
  config?: Record<string, any>;
  env?: InstanceEnvEntry[];
  enabled?: boolean;
}

export interface Room {
  room_id: string;
  title: string;
  workspace_path: string;
  active_seats: string[];
  seat_configs: SeatConfig[];
  layout: 'stream' | 'split';
  default_access_mode: string;
  worktree_enabled?: boolean;
  primary_writer?: string;
  serial_writers?: boolean;
  mcp_profile?: 'lean' | 'full';
  auto_mode?: 'group' | 'off' | 'consensus' | 'complete';
  auto_max_rounds?: number;
  auto_compact?: boolean;
  pinned?: boolean;
  unread?: boolean;
  archived?: boolean;
  has_running?: boolean;
  created_at?: number;
  updated_at: number;
}

export interface ConcileEvent {
  display_content?: string;
  seq: number;
  event_id: string;
  room_id: string;
  round_id: string;
  author_seat: string;
  kind: string;
  target_seats: string[];
  content: string;
  metadata: Record<string, any>;
  created_at: number;
}

export interface SeatRunState {
  status: string;
  provider?: string;
  label?: string;
  model?: string;
  effort?: string;
  access_mode?: string;
  slash?: string;
  partial_text?: string;
  partial_thinking?: string;
  activity?: string;
  quiet_since?: number;
  quiet_tool?: boolean;
  last_progress_at?: number;
  queued_note_mode?: 'both' | 'inline' | '';
  transport?: string;
  thread_id?: string;
  turn_id?: string;
  error?: string;
  partial_event_id?: string;
  duration_ms?: number;
}

export interface ConcileRun {
  run_id: string;
  room_id: string;
  round_id: string;
  mode: string;
  status: string;
  prompt_preview: string;
  seat_states: Record<string, SeatRunState>;
  dissent?: { detected?: boolean; notes?: string[] };
  created_at: number;
}

export interface EffectiveSeatPolicy {
  configured_access_mode: string;
  effective_access_mode: string;
  enforceable: boolean;
  blocked: boolean;
  enforcement?: string;
  blocks_file_writes?: boolean;
  blocks_shell?: boolean;
  blocks_mcp_mutations?: boolean;
  reason?: string;
}

export interface PendingInteraction {
  interaction_id: string;
  room_id: string;
  goal_id: string;
  seat_handle: string;
  kind: string;
  status: string;
  payload: Record<string, any>;
  scope: Record<string, any>;
}

export interface AttachmentRecord {
  attachment_id: string;
  room_id: string;
  seat_handle?: string;
  filename: string;
  mime_type: string;
  size_bytes: number;
  sha256?: string;
  blob_name?: string;
  storage_path?: string;
  preview?: string;
  created_at?: number;
  deduplicated?: boolean;
}

export interface WorkflowStepRecord {
  name?: string;
  title?: string;
  status?: string;
  seat?: string;
  seat_handle?: string;
  [k: string]: any;
}

export interface WorkflowRecord {
  workflow_id: string;
  driver_run_id?: string;
  room_id: string;
  kind: string;
  objective: string;
  acceptance_criteria?: string;
  status: string;
  current_step_index: number;
  steps: WorkflowStepRecord[];
  artifacts?: Record<string, any>;
  verifier_seat?: string;
  verifier_budget?: Record<string, any>;
  verifier_result?: {
    verdict?: string;
    summary?: string;
    passed?: boolean;
    [k: string]: any;
  };
  builder_seat?: string;
  revision?: number;
  created_at?: number;
  updated_at?: number;
}

export interface WorktreeRecord {
  room_id: string;
  seat_handle: string;
  git_root?: string;
  worktree_path?: string;
  base_commit?: string;
  current_head?: string;
  branch?: string;
  diff_stat?: string;
  changed_files: string[];
  diff_text?: string;
  patch_sha256?: string;
  clean: boolean;
  test_status?: Record<string, any>;
  created_at?: number;
  updated_at?: number;
}

export interface WorktreePatchPreview {
  room_id: string;
  seat_handle: string;
  base_commit?: string;
  patch_sha256?: string;
  can_apply?: boolean;
  diff_stat?: string;
  diff_text?: string;
  changed_files?: string[];
}

export interface SeatSessionRecord {
  seat_handle: string;
  external_thread_id?: string;
  transport?: string;
  last_projected_seq?: number;
  context_gaps?: Array<{seq: number; chars: number; missing: number[][]; revision: string; requested: boolean}>;
  last_usage?: Record<string, any>;
}

export interface GoalSummary {
  revision?: number;
  objective?: string;
  checkpoint?: { review_event_id?: string; cost_uncertain?: boolean };
  goal_id: string;
  seat_handle: string;
  status: string;
}

export type WorkState = 'draft' | 'pending' | 'forwarded' | 'acknowledged' | 'running' | 'waiting' |
  'review' | 'blocked' | 'completed' | 'cancelled' | 'failed';

export interface WorkItem {
  draft_seen_seq?: number;
  resume_digest?: string;
  resume_targets?: string[];
  match_id?: string;
  match_reason?: 'reference' | 'location';
  check_now_eligible?: boolean;
  duplicate_of?: string;
  dependency_state?: string;
  forward_claimed?: boolean;
  room_id: string;
  item_id: string;
  kind: 'request' | 'job' | 'decision';
  source: string;
  target: string;
  summary: string;
  origin: string;
  reference: string;
  resource: string;
  depends_on: string;
  due_at?: number | null;
  state: WorkState;
  revision: number;
  detail: string;
  allowed_next: WorkState[];
  check_eligible?: boolean;
  check_status?: string;
  created_at: number;
  updated_at: number;
}

export interface WorkDraft {
  reference?: string;
  draft_id: string;
  run_id: string;
  source: string;
  target: string;
  summary: string;
  signal: string;
}

export interface WorkReview {
  digest: string;
  targets: string[];
  items: string[];
  pause_seq: number;
}

export interface Snapshot {
  work_review?: WorkReview | null;
  work_team?: WorkReview | null;
  work_items?: WorkItem[];
  work_open?: number;
  work_blockers?: Record<string, number>;
  work_total?: number;
  work_stamp?: number;
  work_drafts?: WorkDraft[];
  incremental?: boolean;
  after_seq?: number;
  room: Room;
  rooms: Room[];
  seat_sessions?: SeatSessionRecord[] | Record<string, SeatSessionRecord>;
  events: ConcileEvent[];
  runs: ConcileRun[];
  active_run: ConcileRun | null;
  active_runs?: ConcileRun[];
  goals?: GoalSummary[];
  catalog_revision?: string;
  effective_seat_policies?: Record<string, EffectiveSeatPolicy>;
  pending_interactions?: PendingInteraction[];
  workspace_recovery_interactions?: PendingInteraction[];
  attachments?: AttachmentRecord[];
  workflows?: WorkflowRecord[];
  worktrees?: WorktreeRecord[];
}

export interface ModelEntry {
  id: string;
  displayName?: string;
  defaultEffort?: string;
  efforts?: string[];
  profile?: string;
  hermesProvider?: string;
  group?: string;
  groupKind?: string;
  resolvedModel?: string;
  resolvedProvider?: string;
}

export interface ProviderCatalog {
  label: string;
  available: boolean;
  models: ModelEntry[];
  defaultEffort?: string;
  defaultEfforts?: string[];
  profiles?: string[];
  accessModes: { id: string; label: string; blocked?: boolean }[];
}

export interface SeatCapabilityEntry {
  execution_kind: string;
  available: boolean;
  reason?: string;
  min_version?: string;
}

export interface SlashCommandSpec {
  name: string;
  usage: string;
  description: string;
  badges: string[];
  insert: string;
  origin?: string;
  execution_kind?: 'native' | 'concile' | 'prompt_template' | 'native_ui_only' | string;
  execution_kind_label?: string;
  requires_single_seat?: boolean;
  seat_capabilities?: Record<string, SeatCapabilityEntry>;
  available?: boolean;
  unavailable_reason?: string;
  native_ui_hint?: string;
  mixed_or_unavailable?: boolean;
  collision?: boolean;
  shadowed_builtin?: string;
}

export interface Catalog {
  providers: Partial<Record<ProviderId, ProviderCatalog>>;
  providerInstances?: ProviderInstance[];
  providerDrivers?: DriverDescriptor[];
  workspaces: string[];
  slashCommands?: SlashCommandSpec[];
  catalogRevision?: string;
}


export interface LiveCardRefs {
  card: HTMLDivElement;
  dotEl: HTMLSpanElement;
  statusPill: HTMLSpanElement;
  seatStopBtn: HTMLButtonElement;
  activityEl: HTMLDivElement;
  progressEl: HTMLDivElement;
  repeatedMarker?: boolean;
  progressTimer?: number;
  thinkingDetails: HTMLDetailsElement;
  thinkingSummary: HTMLElement;
  thinkingBody: HTMLDivElement;
  mdView: StreamingMarkdownView;
  errorEl: HTMLDivElement;
  placeholderEl: HTMLDivElement;
  steerRow: HTMLDivElement | null;
  steerInput?: HTMLInputElement | null;
  steerBtn?: HTMLButtonElement | null;
  supportsLiveSteer?: boolean;
  isQueued?: boolean;
  steerBusy?: boolean;
  steerModeKey?: string;
  runId: string;
  lastTurnId: string;
  lastThinking: string;
  lastText: string;
  lastError: string;
  lastStatus: string;
  lastRawStatus: string;
  lastActivity: string;
  thinkingDirty: boolean;
}

/** One hit of the `search` dispatch action; `snippet` marks matches with `highlight.open`/`highlight.close`. */
export interface SearchHit {
  room_id: string;
  room_title: string;
  seq: number;
  event_id: string;
  round_id: string;
  author_seat: string;
  kind: string;
  created_at: number;
  snippet: string;
}

export interface SearchPage {
  hits: SearchHit[];
  has_more: boolean;
  limit: number;
  offset: number;
  highlight?: { open: string; close: string };
}

/** One reply of the `export_room_chunk` dispatch action (a base64 byte range of the export document). */
export interface ExportChunk {
  exported_at: number;
  byte_offset: number;
  chunk_length: number;
  total_bytes: number;
  sha256: string;
  chunk_base64: string;
  next_offset: number | null;
  filename: string;
}
