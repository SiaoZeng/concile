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
  enabled: boolean;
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
  auto_mode?: 'off' | 'consensus' | 'complete';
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
  queued_note_mode?: 'both' | 'inline' | '';
  transport?: string;
  thread_id?: string;
  turn_id?: string;
  error?: string;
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

export interface ScheduleRecord {
  schedule_id: string;
  room_id: string;
  seat_handle: string;
  kind: string;
  expr: string;
  prompt: string;
  budget?: Record<string, any>;
  execution_owner?: string;
  missed_policy?: string;
  status: string;
  next_run_at?: number | null;
  last_run_id?: string;
  created_at?: number;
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
  last_usage?: Record<string, any>;
}

export interface GoalSummary {
  goal_id: string;
  seat_handle: string;
  status: string;
}

export interface Snapshot {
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
  schedules?: ScheduleRecord[];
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
  family?: string;
  origin?: string;
  execution_kind?: 'native' | 'concile' | 'prompt_template' | 'native_ui_only' | string;
  execution_kind_label?: string;
  is_control?: boolean;
  requires_single_seat?: boolean;
  required_access?: string;
  provider_modes?: Record<string, string>;
  seat_capabilities?: Record<string, SeatCapabilityEntry>;
  available?: boolean;
  unavailable_reason?: string;
  native_ui_hint?: string;
  mixed_or_unavailable?: boolean;
  collision?: boolean;
  shadowed_builtin?: string;
  path?: string;
}

export type SlashCommandEntry = SlashCommandSpec;

export interface Catalog {
  providers: Partial<Record<ProviderId, ProviderCatalog>>;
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
  lastActivity: string;
  thinkingDirty: boolean;
}
