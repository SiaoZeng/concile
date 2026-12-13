/**
 * Concile UI Internationalization (i18n) — English (`en`), Traditional Chinese / Taiwan (`zh-TW`), and German (`de`).
 *
 * - Default locale: `en`.
 * - Auto-detection order on boot: URL `?lang=` -> persisted DB locale -> `localStorage` -> host context locale -> `navigator.languages` -> `en`.
 * - Strict TypeScript key parity: `ZH_TW` and `DE` must satisfy `Record<UiKey, string>`; the shared catalog
 *   (`concile/i18n_shared.json`) must have every locale (`Record<SharedKey, Record<Locale, string>>`).
 */

export type Locale = 'en' | 'zh-TW' | 'de';

export const LOCALE_OPTIONS: ReadonlyArray<{ id: Locale; shortLabel: string; label: string }> = [
  { id: 'en', shortLabel: 'EN', label: 'English' },
  { id: 'zh-TW', shortLabel: '繁中', label: '繁體中文（台灣）' },
  { id: 'de', shortLabel: 'DE', label: 'Deutsch' },
];

const STORAGE_KEY = 'concile.locale';

export function normalizeLocale(raw: unknown): Locale | null {
  if (typeof raw !== 'string') return null;
  const norm = raw.trim().toLowerCase().replace(/_/g, '-');
  if (!norm) return null;
  if (
    norm === 'tw' ||
    norm === 'zh-tw' ||
    norm === 'zh-hant' ||
    norm.startsWith('zh-hant-') ||
    norm === 'zh-hk' ||
    norm === 'zh-mo' ||
    norm === 'zh'
  ) {
    return 'zh-TW';
  }
  if (norm === 'de' || norm.startsWith('de-')) return 'de';
  if (norm === 'en' || norm.startsWith('en-')) return 'en';
  return null;
}

export function readUrlLocale(): Locale | null {
  try {
    const params = new URLSearchParams(window.location.search);
    return normalizeLocale(params.get('lang') || params.get('locale'));
  } catch {
    return null;
  }
}

export function readStoredLocale(): Locale | null {
  try {
    return normalizeLocale(window.localStorage.getItem(STORAGE_KEY));
  } catch {
    return null;
  }
}

export function writeStoredLocale(locale: Locale): void {
  try {
    window.localStorage.setItem(STORAGE_KEY, locale);
  } catch {
    // Sandboxed iframe without storage access — DB persistence still syncs across hosts.
  }
}

export function detectBrowserLocale(): Locale {
  try {
    const candidates: string[] = [];
    if (Array.isArray(navigator.languages)) candidates.push(...navigator.languages);
    if (navigator.language) candidates.push(navigator.language);
    for (const c of candidates) {
      const hit = normalizeLocale(c);
      if (hit) return hit;
    }
  } catch {
    // Non-browser environment (e.g. Node tests)
  }
  return 'en';
}

// <i18n-catalog> `ui/build.mjs` (`createCompactI18nPlugin`) replaces this region with compact tables.
import SHARED_CATALOG from '../../concile/i18n_shared.json';

/**
 * Keys the server names for the UI to render (driver config `label_key` / `help_key`, `instance.reason.<code>`).
 * Single source: `concile/i18n_shared.json`, which `concile/i18n.py` merges into the server catalog. A key lives
 * either there or in the UI-only tables below, never in both (the build fails on a duplicate).
 */
export type SharedKey = keyof typeof SHARED_CATALOG;
const SHARED: Record<SharedKey, Record<Locale, string>> = SHARED_CATALOG;

/** UI-only text. */
const EN = {
  // Sidebar & Shell
  'sidebar.projects': 'Projects',
  'sidebar.newChatTitle': 'New Concile chat',
  'sidebar.version': 'Concile v{version}',
  'sidebar.pinned': 'Pinned',
  'sidebar.generalNoProject': 'General (No project)',
  'sidebar.noProjectTooltip': 'Chats without a project folder',
  'sidebar.newConvInProject': 'New conversation in {project}',
  'sidebar.noConversations': 'No conversations yet',
  'sidebar.archiveCount': 'Archive ({count})',
  'sidebar.unread': 'Unread',
  'sidebar.agentsWorking': 'Agents working…',
  'sidebar.actions': 'Actions',
  'sidebar.newMultiChatTitle': 'New Multi-Chat',

  // Empty state & canvas
  'empty.title': 'Concile Multi-Provider Chat',
  'empty.bodyHtml':
    'Choose your project, providers, models &amp; thinking above. Write normally for <strong>group chat</strong> — or use <code>@neon</code>, <code>@codex</code>, <code>@claude</code>, <code>@hermes</code> for targeted replies (all others read along automatically).',
  'canvas.jumpBottom': '↓ Latest output',
  'canvas.pathCopied': 'Path copied: {path}',

  // Header
  'header.toggleSidebar': 'Toggle chat sidebar',
  'header.editTitle': 'Edit chat title',
  'header.wsPlaceholder': '/path/to/my-project',
  'header.ok': 'OK',
  'header.chooseProject': '📁 Choose project…',
  'header.customPath': '✎ Enter custom path…',
  'header.accessAllTitle': 'Access mode for all providers in this chat',
  'header.accessRead': 'Read',
  'header.accessEdit': 'Edit',
  'header.accessFull': '⚡ Turbo / Full',
  'header.layoutStream': 'Chat',
  'header.layoutSplit': 'Split',
  'header.providersOpen': '⚙ Providers ▲',
  'header.providersClosed': '⚙ Providers ▼',
  'header.languageTitle': 'Interface language (EN / 繁體中文 / DE)',

  // Provider Config Panel
  'provider.removeSeat': 'Remove participant',
  'provider.labelProvider': 'Provider',
  'provider.labelModel': 'Model',
  'provider.labelThinking': 'Thinking',
  'provider.labelAccess': 'Access',
  'provider.roomModeTitle': 'Multi-seat turn execution when sharing one folder without worktrees',
  'provider.roomModeParallel': '⚡ Parallel',
  'provider.roomModeSerial': '🔒 Serial Writers',
  'provider.mcpTitle': 'Child-seat MCP policy · server connections unverified',
  'provider.mcpLean': '🪶 Lean MCPs',
  'provider.mcpFull': '🔌 Full MCPs',
  'provider.autoCompactTitle': 'Allow Concile to compact context at the configured threshold (default 75%)',
  'provider.autoCompactOn': '🗜 Auto-Compact',
  'provider.autoCompactOff': '🗜 Compact: Manual',
  'provider.autoRoundsTitle': 'Round limit for the next Autopilot run. With ∞, stagnation still stops the run.',
  'provider.autoRoundsOption': 'Next run · Max {n}R',
  'provider.autoRoundsUnlimited': 'Next run · ∞ Rounds',
  'provider.hermesProfileDefault': 'Profile default ({profile})',
  'provider.hermesGroupProfiles': 'Profiles',
  'provider.renameHandleTitle': 'Click to rename @handle (empty = auto-sync with model)',
  'provider.handleLockedTitle': 'Locked while a run, goal, workflow, approval, or worktree is active',
  'provider.handleDuplicate': '@{handle} is already in use in this room',
  'provider.handleInvalid': 'Invalid or reserved @handle',
  'provider.addModel': '+ Add another model',
  'provider.reloadCatalog': '↻ Reload models & projects',
  'instance.section': 'Provider instances ({count})',
  'instance.loading': 'Loading provider instances…',
  'instance.default': 'default',
  'instance.status.ready': 'Ready',
  'instance.status.disabled': 'Disabled',
  'instance.status.unavailable': 'Unavailable: {reason}',
  'instance.enable': 'Enable {label}',
  'instance.edit': 'Edit',
  'instance.editTitle': 'Edit instance {id}',
  'instance.delete': 'Delete',
  'instance.deleteTitle': 'Delete instance {id}?',
  'instance.deleteLabel': 'Delete instance {id}',
  'instance.deleteBody': 'Seats that use it become unavailable until you choose another instance.',
  'instance.deleted': 'Instance {id} deleted',
  'instance.new': '+ New instance',
  'instance.newTitle': 'New provider instance',
  'instance.save': 'Save',
  'instance.cancel': 'Cancel',
  'instance.saved': 'Instance {id} saved',
  'instance.compactHybrid': 'Hybrid',
  'instance.compactProvider': 'Provider only',
  'instance.ctxDefault': 'Provider default',
  'instance.ctxOverride': 'Model override {n}',
  'instance.ctxModel': 'Exact model ID',
  'instance.ctxWindow': 'Requested window (tokens)',
  'instance.ctxCodexHint': 'Codex determines the usable window. Loaded threads pick up a new request after the Codex app-server restarts.',
  'instance.ctxAgyHint': 'This limit only affects when Concile compacts. It cannot increase the Antigravity window.',
  'instance.ctxBudget': 'Local limit (tokens)',
  'instance.ctxAuto': 'Automatic',
  'instance.ctxPercent': 'Compact at (%)',
  'instance.ctxActive': 'Active tokens (0 = off)',
  'instance.ctxRemove': 'Remove override',
  'instance.ctxAdd': 'Add model override',
  'instance.ctxInvalid': 'Enter a unique model ID of 1–256 characters without spaces.',
  'instance.ctxRange': 'Enter an integer from {min} to {max}.',
  'instance.ctxLimit': 'Use at most {max} profiles including the default.',
  'instance.compactConcile': 'Concile threshold',
  'instance.defaultLocked': 'Default instance: only label and enabled can change. Create another instance for a different configuration.',
  'instance.field.id': 'Instance ID',
  'instance.field.driver': 'Driver',
  'instance.field.label': 'Label',
  'instance.driver.openai_http': 'OpenAI-compatible HTTP',
  'instance.env': 'Environment overlay',
  'instance.envName': 'Variable name',
  'instance.envKind': 'Kind',
  'instance.envValue': 'Value',
  'instance.envRef': 'Reference',
  'instance.envAdd': '+ Variable',
  'instance.envRemove': 'Remove variable {name}',
  'instance.refHint': 'Secrets (names with key, token, secret, password, passwd, credential) only as reference: env:NAME or keychain:SERVICE:ACCOUNT.',
  'instance.err.id': 'Instance ID: 1–48 characters, lowercase letters, digits, - and _, starting with a letter or digit.',
  'instance.err.idTaken': 'Instance ID {id} already exists.',
  'instance.err.required': '{field} is required.',
  'instance.err.url': '{field} must start with http:// or https://.',
  'instance.err.secretRef': '{name} is secret: enter a reference (env:NAME or keychain:SERVICE:ACCOUNT), not a value.',
  'instance.err.ref': '{name}: a reference must be env:NAME or keychain:SERVICE:ACCOUNT.',
  'instance.err.header': 'Header lines need the form Name: value.',
  'instance.err.secretHeader': 'Header {name} looks like a credential; put the secret into the API key reference instead.',
  'instance.err.envName': 'Variable names must match [A-Za-z_][A-Za-z0-9_]*.',
  'instance.err.envInternal': '{name}: internal CONCILE_* variables cannot be set per instance.',
  'instance.err.envDup': '{name} is defined twice.',
  'instance.err.envMax': 'At most {max} variables.',
  'instance.seatLabel': 'Instance',
  'instance.seatDefault': '{label} (default)',
  'instance.err.redacted': '{name}: the stored value looks like a secret and is not shown; enter a reference (env:NAME or keychain:SERVICE:ACCOUNT) or remove the variable.',
  'instance.err.number': '{field} must be a number.',
  'instance.modelsProblem': 'Models: {reason}',
  'provider.name.antigravity': 'Antigravity (Gemini / Claude)',
  'provider.name.codex': 'ChatGPT / Codex',
  'provider.name.claude': 'Claude Code',
  'provider.name.hermes': 'Hermes Agent',
  'provider.name.opencode': 'OpenCode (ACP)',
  'provider.name.pi': 'Pi Coding Agent (RPC)',
  'provider.name.acp': 'ACP Agent',
  'provider.name.hermes_acp': 'Hermes (ACP)',

  // Access mode labels
  'access.plan': 'Plan',
  'access.planReadOnly': 'Plan (Read-Only)',
  'access.readOnly': 'Read-Only',
  'access.safeReadOnly': 'Read-Only (Unavailable)',
  'ctx.fetch': '@{seat} · Load gap #{seq}',
  'ctx.queued': '@{seat} · #{seq} queued',
  'ctx.next': 'Next regular chat, within budget. Missing ranges {ranges} of {count} characters.',
  'ctx.accept': '@{seat} · Confirm goal achieved',
  'ctx.unloaded': 'Reply outside loaded history.',
  'ctx.excerpt': '@{seat} received #{seq} · {ranges} of {count}',
  'ctx.progress': 'Progress {age}s ago',
  'ctx.wait': '@{source} → @{seat} · {age}s',
  'ctx.check': 'Check in {n}s',
  'ctx.elapsed': 'Wait expired',
  'ctx.repeat': 'Repeated status lines. No turn end yet.',
  'ctx.request': 'Requested {value} · unconfirmed',
  'ctx.dirs': 'Extra paths sent · {n}',
  'ctx.isolated': 'Isolated side question',
  'ctx.fork': 'Native fork',
  'ctx.uncertain': 'Cost uncertain',
  'access.acceptEdits': 'Accept edits · tools may need approval',
  'access.workspaceWrite': 'Workspace Write',
  'access.workspaceEdit': 'Workspace Edit (Unavailable)',
  'access.turboMode': 'Turbo Mode',
  'access.fullAccess': 'Full Access',
  'access.fullAccessYolo': 'Full Access (Yolo)',
  'access.unavailable': 'Unavailable',
  'policy.blockedHint': 'Blocked: {reason}',
  'policy.switchModeBtn': 'Switch to {mode}',

  // Context Menu (8-item)
  'menu.rename': 'Rename',
  'menu.pin': 'Pin',
  'menu.unpin': 'Unpin',
  'menu.markUnread': 'Mark Unread',
  'menu.markRead': 'Mark Read',
  'menu.copy': 'Copy',
  'menu.copyTranscript': 'Transcript (Markdown)',
  'menu.copyTranscriptLabel': 'Transcript',
  'menu.copyLastRound': 'Last Round',
  'menu.copyProjectPath': 'Project Path',
  'menu.copyRoomId': 'Room ID',
  'menu.split': 'Split',
  'menu.switchToStream': 'Chat View (Stream)',
  'menu.switchToSplit': 'Split View (Columns)',
  'menu.forkStream': 'Copy history → Chat',
  'menu.forkSplit': 'Copy history → Split',
  'menu.stop': 'Stop',
  'menu.archive': 'Archive',
  'menu.unarchive': 'Unarchive',
  'menu.delete': 'Delete',
  'confirm.deleteRoomTitle': 'Delete this chat?',
  'confirm.deleteRoomBody': '“{title}” and its full history will be permanently deleted.',
  'confirm.cancel': 'Cancel',
  'confirm.fullAccessTitle': 'Grant full access to all seats?',
  'confirm.fullAccessBody': '{n} enabled seat(s) will be able to run shell commands and write files without approval.',

  // Toasts
  'toast.nothingToCopy': 'Nothing to copy',
  'toast.copied': '{label} copied',
  'toast.clipboardBlocked': 'Clipboard access blocked',
  'toast.chatForked': 'Chat history copied',
  'toast.splitForked': 'History copied to split view',
  'toast.unarchived': 'Restored from archive',
  'toast.archived': 'Archived',
  'toast.deleted': 'Chat deleted',
  'toast.stopped': 'Run stopped',
  'composer.cancelledBeforeSend': 'Stopped before sending.',

  // Banners
  'banner.notice': 'Notice:',

  // Composer & Mention Bar
  'composer.placeholder':
    'Message all — /goal, /plan, /review … or @neon / @codex / @claude / @hermes … (Enter = Send)',
  'composer.commandsChip': '/ Commands',
  'composer.commandsTitle': 'Slash commands (/goal, /plan, /grill-me, /compact, /review, /boost …)',
  'composer.allChip': '@all',
  'composer.effortTitle': 'Quick thinking effort for all active seats (xhigh can take several minutes)',
  'composer.effortMixed': 'mixed',
  'composer.autoTitle': 'Autopilot mode: Off (1 round), Consensus (discuss until agreed), Until Done (execute + discuss on blockers)',
  'composer.autoOff': 'Auto: Off',
  'composer.autoConsensus': 'Auto: Consensus',
  'composer.autoComplete': 'Auto: Until Done',
  'composer.ctxCompacted': 'Compacted ✓',
  'composer.ctxReported': 'Last reported context window: {tokens} tokens',
  'composer.compactTooltip': 'Context usage for @{seat} — click to run /compact',
  'composer.send': 'Send',
  'composer.sending': 'Sending…',
  'composer.stop': 'Stop',
  'composer.stopping': 'Stopping…',
  'composer.discuss': '⇄ Discuss',
  'composer.discussTitle': 'All active providers read each other’s latest replies and respond directly',
  'composer.noOneActive': 'no one active',
  'composer.routeTargeted': '{slashTag}Targeted to {names} (others read along)',
  'composer.routeGroup': '{slashTag}Group chat to {names}',
  'composer.routeBusySuffix': ' · ⏳ {busy} still working (will queue)',
  'composer.routeLiveSteerSuffix': ' · ⚡ live-steers {seat}',
  'composer.routeGoalSerialWarn': ' · ⏳ serial in shared folder (/worktree enable for parallel)',
  'composer.routeQueuedNoteSuffix': ' · 📝 attaches as pre-turn note for queued {queued}',
  'composer.slashGoalClear': '⚡ /goal clear (Codex thread/goal/clear) · ',
  'composer.slashGoal': '⚡ /goal (AGY native + Codex thread/goal/set · unlimited) · ',
  'composer.slashCompact': '⚡ /compact (AGY native + Codex thread/compact/start) · ',
  'composer.slashReview': '⚡ /review (Codex review/start + all) · ',
  'composer.slashBtw': '⚡ /btw (side question · keeps Autopilot running) · ',
  'composer.slashBtwIdle': '⚡ /btw (side question) · ',
  'autopilot.continueBtn': '▶ New follow-up',
  'autopilot.replyBtn': '✎ Reply',
  'autopilot.continuePrompt': 'Continue cleanly from the last completed step and execute the remaining tasks.',
  'autopilot.continueConsensusPrompt': 'Continue the discussion from the last point and work toward consensus.',
  'autopilot.continueOffHint': 'Autopilot is currently Off — sends a single follow-up round',

  // Messages & Live Cards
  'msg.you': 'You',
  'msg.allTargets': 'All',
  'msg.charsK': '{k}k chars',
  'msg.expand': 'Expand full message ▾',
  'msg.collapse': 'Collapse message ▴',
  'msg.thinkingPill': 'Thinking: {effort}',
  'msg.showThinking': 'Show Thinking / Reasoning',
  'msg.thinkingLive': 'Thinking (live)…',
  'msg.pendingSending': 'sending…',
  'msg.statusQueued': 'queued',
  'msg.statusRunning': 'running',
  'msg.statusStreaming': 'streaming',
  'msg.statusStopping': 'stopping…',
  'msg.statusCancelled': 'cancelled',
  'msg.statusInterrupted': 'interrupted',
  'msg.statusError': 'error',
  'msg.partialCheckpoint': 'Partial progress (interrupted)',
  'msg.terminalErrorNotice': 'Run ended without reply',
  'msg.placeholderWorking': 'Working / waiting for stream…',
  'msg.placeholderQueued': 'Waiting cleanly for the previous turn to finish…',
  'msg.steerPlaceholder': 'Live-steer Codex (turn/steer)…',
  'msg.steerProviderPlaceholder': 'Live-steer @{seat}…',
  'msg.steerBtn': 'Steer',
  'msg.queuedNotePlaceholder': 'Add note before turn starts…',
  'msg.queuedNoteBtn': 'Queue note',
  'msg.queuedNoteTag': '📝 Queued note',
  'msg.queuedNoteAdded': 'Queued note attached for @{seat}',
  'msg.steerSent': 'Live steering sent to @{seat}',
  'msg.draftMovedToComposer': '@{seat} started — draft moved to composer',

  // Markdown
  'md.imageFallback': 'Image',
  'md.activityLogSummary': 'Pasted activity log ({count} steps)',

  // Relative time
  'time.now': 'now',
  'time.min': '{n}m',
  'time.hour': '{n}h',
  'time.day': '{n}d',
  'time.month': '{n}mo',

  // Errors & Auth
  'error.loadFailed': 'Failed to load.',
  'error.mcpConnectFailed': 'MCP-App host connection failed.',
  'auth.requiredTitle': 'Local host session required',
  'auth.requiredBody': 'Open Concile via your local host (/concile in Hermes or MCP sidebar) to establish a worker-bound session.',
  'auth.exchangeFailed': 'One-time capability expired or already used. Re-open Concile from your local host.',
  'recovery.title': 'Goal recovery required (@{seat})',
  'recovery.changedFiles': 'Observed files: {files}',
  'recovery.resumeBtn': 'Resume from checkpoint',
  'recovery.discardBtn': 'Discard goal (keep files)',
  'recovery.resolvedToast': 'Recovery decision recorded',
  'interaction.approvalTitle': 'Approval required (@{seat})',
  'interaction.userInputTitle': 'Input requested (@{seat})',
  'interaction.approveBtn': 'Approve',
  'interaction.denyBtn': 'Deny',
  'interaction.submitBtn': 'Submit',
  'interaction.cancelBtn': 'Cancel',
  'interaction.resolvedToast': 'Interaction decision sent',
  'interaction.rewindTitle': 'Rewind confirmation · seq #{seq}',
  'interaction.rewindScope': 'Scope: {scope}',
  'interaction.rewindGitVerified': 'Git baseline verified ({head})',
  'interaction.rewindGitUnverified': 'No verified Git baseline — file restore disabled',
  'interaction.rewindChatOnlyBtn': 'Rewind chat only',
  'interaction.rewindChatAndFilesBtn': 'Rewind chat & files',
  'interaction.handoverTitle': 'Handover confirmation · @{source} → @{target} ({provider})',
  'interaction.handoverObjective': 'Objective: {objective}',
  'interaction.handoverStep': 'Open step: {step}',
  'interaction.handoverBudget': 'Remaining budget: {budget}',
  'interaction.handoverPolicy': 'Target policy: {policy}',
  'interaction.budgetUnlimited': 'unlimited',

  // Slash capabilities & badges
  'slash.exec.native': 'Native',
  'slash.exec.concile': 'Concile',
  'slash.exec.prompt_template': 'Prompt template',
  'slash.exec.native_ui_only': 'Native UI only',
  'slash.unavailable': 'Unavailable',
  'slash.nativeUiBlocked': 'Cannot run in headless chat: {hint}',
  'slash.unavailableBlocked': 'Command unavailable: {reason}',
  'slash.collisionHint': 'Disambiguated from /{name}',

  // Telemetry & Decisions
  'msg.recordDecisionBtn': '✓ Decision',
  'msg.recordDecisionTitle': 'Record a summary of this reply as a room decision',
  'msg.decisionBadge': 'Decision',
  'msg.decisionRecordedToast': 'Decision recorded',
  'telemetry.tokens': '{count} tok',
  'telemetry.inOutTokens': 'in {in} / out {out} tok',
  'telemetry.diff': '± diff',
  'telemetry.diffFiles': '± {count} files',
  'telemetry.plan': '☰ plan',
  'telemetry.planSteps': '☰ {count} steps',

  // Attachments
  'composer.attachChip': '📎 + Attach',
  'composer.attachTitle': 'Upload a file attachment to this room',
  'attachment.uploadedToast': 'Attached {name}',
  'attachment.deletedToast': 'Attachment removed',
  'attachment.deleteTitle': 'Remove attachment',
  'attachment.defaultName': 'attachment',
  'attachment.unknownType': 'file',
  'attachment.include': 'Include {name} in this message',
  'attachment.tooLarge': 'File exceeds the 10 MiB attachment limit',
  'attachment.readError': 'Failed to read selected file',

  // Worktrees & Workflows
  'worktree.label': 'Worktrees',
  'worktree.filesCount': '{count} files',
  'worktree.clean': 'clean',
  'worktree.dirty': 'dirty',
  'worktree.previewPatchBtn': 'Preview Patch',
  'worktree.pruneCleanBtn': 'Prune Clean',
  'worktree.prunedToast': 'Pruned {pruned} clean worktree(s) ({skipped} dirty skipped)',
  'worktree.previewTitle': 'Patch preview · @{seat}',
  'worktree.baseCommit': 'base {commit}',
  'worktree.canApplyYes': 'applies cleanly',
  'worktree.canApplyNo': 'conflict / blocked',
  'worktree.noChanges': '(no changes)',
  'worktree.testPassed': 'Tests passed',
  'worktree.testFailed': 'Tests failed',
  'worktree.testUnknown': 'No tests observed for this patch',
  'worktree.confirmApply': 'Apply this patch',
  'worktree.closePreview': 'Close',
  'worktree.filesHeading': '{count} files, {flagged} flagged',
  'worktree.fileNotShown': 'not in preview',
  'worktree.risk.ci': 'CI/automation',
  'worktree.risk.dotfile': 'dotfile',
  'worktree.risk.exec': 'executable',
  'worktree.risk.symlink': 'symlink',
  'worktree.risk.binary': 'binary',
  'worktree.truncClient': 'Truncated: {shown} of {total} chars shown. Show all to enable Apply.',
  'worktree.showFull': 'Show all',
  'worktree.truncServer': 'Server-truncated: {shown} chars of a {bytes}-byte patch; not fully reviewable.',
  'worktree.applyUnreviewed': 'Apply anyway (not fully reviewed)…',
  'worktree.confirmUnreviewed': 'Confirm: apply {bytes} unreviewed bytes',
  'workflow.label': 'Workflow',
  'workflow.resume': 'Resume',
  'workflow.verify': 'Verify',
  'workflow.handoverEvidence': 'Diff {diff} · Tests {tests}',
  'workflow.stepProgress': 'step {current}/{total}',
  'workflow.verdict': 'Verifier: {verdict}',
  'dialog.close': 'Close',
  'search.open': 'Search messages (Ctrl/⌘+K)',
  'search.title': 'Search messages',
  'search.placeholder': 'Words or "exact phrase"',
  'search.scopeRoom': 'This chat only',
  'search.searching': 'Searching…',
  'search.noHits': 'No matches.',
  'search.resultsCount': '{count} matches shown.',
  'search.more': 'Load more',
  'search.hitMeta': '{room} · @{seat} · {age}',
  'search.notLoaded': 'This message is older than the loaded history (latest 150 messages).',
  'menu.exportRoom': 'Export (JSON)',
  'roomio.import': 'Import a chat (JSON export)',
  'roomio.exporting': 'Exporting… {percent}%',
  'roomio.exported': 'Chat exported ({kib} KiB).',
  'roomio.changedDuringExport': 'The chat changed during the export. Export it again.',
  'roomio.hashMismatch': 'Export failed: the downloaded data does not match its SHA-256 checksum.',
  'roomio.verifyUnavailable': 'Export failed: this browser cannot verify the download (no WebCrypto).',
  'roomio.downloadUnsupported': 'This host cannot save files. Open Concile in the browser (HTTP mode) to export.',
  'roomio.downloadRefused': 'Export not saved: the host refused or cancelled the download.',
  'roomio.fileTooLarge': 'The file exceeds the import limit of {mib} MiB.',
  'roomio.importing': 'Importing…',
  'roomio.imported': 'Chat imported as a new, read-only chat.',
  'notify.title': 'Concile',
  'notify.toggle': 'Browser notifications when a turn ends or input is needed',
  'notify.enabled': 'Browser notifications on.',
  'notify.disabled': 'Browser notifications off; in-app notices stay on.',
  'notify.blocked': 'Browser notifications are blocked here; in-app notices stay on.',
  'notify.turnEnded': 'Turn finished: {room}',
  'notify.waiting': '@{seat} is waiting for your decision in {room}',
  'a11y.sidebar': 'Conversations',
  'a11y.transcript': 'Chat history',
  'a11y.liveZone': 'Running replies',
  'a11y.slashCommands': 'Slash commands',
  'a11y.composer': 'Message',
  'a11y.layout': 'Layout',
  'a11y.seatStatus': '@{seat}: {status}',
  'a11y.newReply': 'New reply from @{seat}',
  'a11y.newReplies': '{count} new replies',
  'a11y.newNote': 'Note: {text}',
  'costs.open': 'Usage and cost',
  'costs.title': 'Usage and cost · {room}',
  'costs.scope': 'Summed from the {count} loaded messages of this chat.',
  'costs.empty': 'No replies with usage data yet.',
  'costs.bySeat': 'By seat',
  'costs.byInstance': 'By instance',
  'costs.unknownInstance': 'Unknown instance',
  'costs.seat': 'Seat',
  'costs.instance': 'Instance',
  'costs.turns': 'Replies',
  'costs.input': 'Input tokens',
  'costs.output': 'Output tokens',
  'costs.total': 'Total tokens',
  'costs.cost': 'Cost',
  'costs.sum': 'Total',
  'costs.unpriced': '{count} replies without a reported cost (not included).',
  'diff.mode': 'Diff view',
  'diff.inline': 'Inline',
  'diff.split': 'Side by side',
  'diff.collapseAll': 'Collapse all',
  'diff.expandAll': 'Expand all',
  'diff.largeFile': 'large: {lines} lines',
  'diff.largeCollapsed': '{count} large files collapsed: open them to enable Apply',
} as const;

type UiKey = keyof typeof EN;
export type MessageKey = UiKey | SharedKey;

const ZH_TW: Record<UiKey, string> = {
  // Sidebar & Shell
  'sidebar.projects': '專案',
  'sidebar.newChatTitle': '新增 Concile 對話',
  'sidebar.version': 'Concile v{version}',
  'sidebar.pinned': '已釘選',
  'sidebar.generalNoProject': '一般（無專案）',
  'sidebar.noProjectTooltip': '未綁定專案資料夾的對話',
  'sidebar.newConvInProject': '在「{project}」新增對話',
  'sidebar.noConversations': '尚無對話',
  'sidebar.archiveCount': '封存（{count}）',
  'sidebar.unread': '未讀',
  'sidebar.agentsWorking': '代理執行中…',
  'sidebar.actions': '更多操作',
  'sidebar.newMultiChatTitle': '新多模型對話',

  // Empty state & canvas
  'empty.title': 'Concile 多模型協作對話',
  'empty.bodyHtml':
    '請在上方選擇專案、供應商、模型與思考強度。直接輸入即可進行<strong>群組對話</strong>，或使用 <code>@neon</code>、<code>@codex</code>、<code>@claude</code>、<code>@hermes</code> 指定回覆對象（其餘成員會自動同步閱讀）。',
  'canvas.jumpBottom': '↓ 最新輸出',
  'canvas.pathCopied': '已複製路徑：{path}',

  // Header
  'header.toggleSidebar': '切換側邊欄',
  'header.editTitle': '編輯對話標題',
  'header.wsPlaceholder': '/path/to/my-project',
  'header.ok': '確定',
  'header.chooseProject': '📁 選擇專案…',
  'header.customPath': '✎ 輸入自訂路徑…',
  'header.accessAllTitle': '此對話中所有供應商的存取模式',
  'header.accessRead': '唯讀',
  'header.accessEdit': '編輯',
  'header.accessFull': '⚡ 全權 / Turbo',
  'header.layoutStream': '串流',
  'header.layoutSplit': '並排',
  'header.providersOpen': '⚙ 供應商 ▲',
  'header.providersClosed': '⚙ 供應商 ▼',
  'header.languageTitle': '介面語言（EN / 繁體中文 / DE）',

  // Provider Config Panel
  'provider.removeSeat': '移除參與者',
  'provider.labelProvider': '供應商',
  'provider.labelModel': '模型',
  'provider.labelThinking': '思考強度',
  'provider.labelAccess': '存取權限',
  'provider.roomModeTitle': '共用資料夾（未啟用 Worktree）時的多席位執行方式',
  'provider.roomModeParallel': '⚡ 平行',
  'provider.roomModeSerial': '🔒 序列寫入',
  'provider.mcpTitle': '子代理 MCP 政策 · 伺服器連線未驗證',
  'provider.mcpLean': '🪶 精簡 MCP',
  'provider.mcpFull': '🔌 完整 MCP',
  'provider.autoCompactTitle': '允許 Concile 在上下文使用量達設定門檻時壓縮（預設 75%）',
  'provider.autoCompactOn': '🗜 自動壓縮',
  'provider.autoCompactOff': '🗜 壓縮：手動',
  'provider.autoRoundsTitle': '下次自動駕駛的輪數上限。選擇 ∞ 仍會在進度停滯時停止。',
  'provider.autoRoundsOption': '下次最多 {n} 輪',
  'provider.autoRoundsUnlimited': '下次 ∞ 輪（不限）',
  'provider.hermesProfileDefault': '設定檔預設（{profile}）',
  'provider.hermesGroupProfiles': '設定檔',
  'provider.renameHandleTitle': '點擊重新命名 @handle（清空即可自動跟隨模型）',
  'provider.handleLockedTitle': '執行、目標、工作流、核准或 Worktree 進行中時已鎖定',
  'provider.handleDuplicate': '@{handle} 在此聊天室已被使用',
  'provider.handleInvalid': '無效或保留的 @handle',
  'provider.addModel': '+ 新增其他模型',
  'provider.reloadCatalog': '↻ 重新載入模型與專案',
  'instance.section': '供應商執行個體（{count}）',
  'instance.loading': '正在載入供應商執行個體…',
  'instance.default': '預設',
  'instance.status.ready': '就緒',
  'instance.status.disabled': '已停用',
  'instance.status.unavailable': '無法使用：{reason}',
  'instance.enable': '啟用 {label}',
  'instance.edit': '編輯',
  'instance.editTitle': '編輯執行個體 {id}',
  'instance.delete': '刪除',
  'instance.deleteTitle': '要刪除執行個體 {id} 嗎？',
  'instance.deleteLabel': '刪除執行個體 {id}',
  'instance.deleteBody': '使用此執行個體的席位將無法使用，直到你選擇其他執行個體。',
  'instance.deleted': '已刪除執行個體 {id}',
  'instance.new': '+ 新增執行個體',
  'instance.newTitle': '新增供應商執行個體',
  'instance.save': '儲存',
  'instance.cancel': '取消',
  'instance.saved': '已儲存執行個體 {id}',
  'instance.compactHybrid': '混合模式',
  'instance.compactProvider': '僅由供應商處理',
  'instance.ctxDefault': '供應商預設值',
  'instance.ctxOverride': '模型自訂設定 {n}',
  'instance.ctxModel': '完整模型 ID',
  'instance.ctxWindow': '要求的視窗大小（詞元）',
  'instance.ctxCodexHint': '可用視窗由 Codex 決定。已載入的對話串會在 Codex app-server 重新啟動後套用新要求。',
  'instance.ctxAgyHint': '此上限只影響 Concile 觸發壓縮的時機，無法擴大 Antigravity 的視窗。',
  'instance.ctxBudget': '本機上限（詞元）',
  'instance.ctxAuto': '自動',
  'instance.ctxPercent': '壓縮門檻（%）',
  'instance.ctxActive': '使用中詞元上限（0 為關閉）',
  'instance.ctxRemove': '移除自訂設定',
  'instance.ctxAdd': '新增模型自訂設定',
  'instance.ctxInvalid': '請輸入不重複的模型 ID，長度為 1 至 256 個字元，不含空格。',
  'instance.ctxRange': '請輸入 {min} 至 {max} 的整數。',
  'instance.ctxLimit': '含預設值在內最多可設定 {max} 組。',
  'instance.compactConcile': 'Concile 門檻',
  'instance.defaultLocked': '預設執行個體：只能變更標籤與啟用狀態。若需要不同設定，請另建執行個體。',
  'instance.field.id': '執行個體 ID',
  'instance.field.driver': '驅動程式',
  'instance.field.label': '標籤',
  'instance.driver.openai_http': 'OpenAI 相容 HTTP',
  'instance.env': '環境變數覆寫',
  'instance.envName': '變數名稱',
  'instance.envKind': '類型',
  'instance.envValue': '值',
  'instance.envRef': '參照',
  'instance.envAdd': '+ 變數',
  'instance.envRemove': '移除變數 {name}',
  'instance.refHint': '機密（名稱含 key、token、secret、password、passwd、credential）只能以參照輸入：env:NAME 或 keychain:SERVICE:ACCOUNT。',
  'instance.err.id': '執行個體 ID：1–48 個字元，限小寫字母、數字、- 與 _，且須以字母或數字開頭。',
  'instance.err.idTaken': '執行個體 ID {id} 已存在。',
  'instance.err.required': '{field} 為必填。',
  'instance.err.url': '{field} 必須以 http:// 或 https:// 開頭。',
  'instance.err.secretRef': '{name} 屬於機密：請輸入參照（env:NAME 或 keychain:SERVICE:ACCOUNT），不要輸入值。',
  'instance.err.ref': '{name}：參照必須是 env:NAME 或 keychain:SERVICE:ACCOUNT。',
  'instance.err.header': '標頭每行須為 Name: value 格式。',
  'instance.err.secretHeader': '標頭 {name} 看起來像憑證；請改用 API 金鑰參照存放機密。',
  'instance.err.envName': '變數名稱須符合 [A-Za-z_][A-Za-z0-9_]*。',
  'instance.err.envInternal': '{name}：內部 CONCILE_* 變數不能依執行個體設定。',
  'instance.err.envDup': '{name} 重複定義。',
  'instance.err.envMax': '最多 {max} 個變數。',
  'instance.seatLabel': '執行個體',
  'instance.seatDefault': '{label}（預設）',
  'instance.err.redacted': '{name}：已儲存的值看起來像機密，因此不顯示；請輸入參照（env:NAME 或 keychain:SERVICE:ACCOUNT）或移除此變數。',
  'instance.err.number': '{field} 必須是數字。',
  'instance.modelsProblem': '模型：{reason}',
  'provider.name.antigravity': 'Antigravity（Gemini / Claude）',
  'provider.name.codex': 'ChatGPT / Codex',
  'provider.name.claude': 'Claude Code',
  'provider.name.hermes': 'Hermes Agent',
  'provider.name.opencode': 'OpenCode（ACP）',
  'provider.name.pi': 'Pi Coding Agent（RPC）',
  'provider.name.acp': 'ACP 代理',
  'provider.name.hermes_acp': 'Hermes (ACP)',

  // Access mode labels
  'access.plan': '規劃',
  'access.planReadOnly': '規劃（唯讀）',
  'access.readOnly': '唯讀',
  'access.safeReadOnly': '唯讀（不支援）',
  'ctx.fetch': '@{seat} · 補送 #{seq}',
  'ctx.queued': '@{seat} · #{seq} 已排程',
  'ctx.next': '下次一般對話將依預算補送。共 {count} 字，缺少 {ranges}。',
  'ctx.accept': '@{seat} · 確認完成目標',
  'ctx.unloaded': '回覆超出已載入記錄。',
  'ctx.excerpt': '@{seat} 已收到 #{seq} · {ranges} / {count}',
  'ctx.progress': '{age} 秒前有進度',
  'ctx.wait': '@{source} → @{seat} · {age} 秒',
  'ctx.check': '{n} 秒後檢查',
  'ctx.elapsed': '等待已逾時',
  'ctx.repeat': '多次狀態標記，回合尚未結束。',
  'ctx.request': '要求 {value} · 未確認',
  'ctx.dirs': '已傳送額外路徑 · {n}',
  'ctx.isolated': '獨立提問',
  'ctx.fork': '原生分支',
  'ctx.uncertain': '費用未確認',
  'access.acceptEdits': '允許編輯 · 工具可能需核准',
  'access.workspaceWrite': '工作區寫入',
  'access.workspaceEdit': '工作區編輯（不支援）',
  'access.turboMode': 'Turbo 全權模式',
  'access.fullAccess': '完整權限',
  'access.fullAccessYolo': '完整權限（Yolo）',
  'access.unavailable': '無法使用',
  'policy.blockedHint': '已封鎖：{reason}',
  'policy.switchModeBtn': '切換至 {mode}',

  // Context Menu (8-item)
  'menu.rename': '重新命名',
  'menu.pin': '釘選',
  'menu.unpin': '取消釘選',
  'menu.markUnread': '標記為未讀',
  'menu.markRead': '標記為已讀',
  'menu.copy': '複製',
  'menu.copyTranscript': '對話紀錄（Markdown）',
  'menu.copyTranscriptLabel': '對話紀錄',
  'menu.copyLastRound': '最後一輪',
  'menu.copyProjectPath': '專案路徑',
  'menu.copyRoomId': '房間 ID',
  'menu.split': '並排 / 分支',
  'menu.switchToStream': '串流檢視（Chat）',
  'menu.switchToSplit': '並排檢視（Split）',
  'menu.forkStream': '複製記錄 → 對話',
  'menu.forkSplit': '複製記錄 → 並排',
  'menu.stop': '停止',
  'menu.archive': '封存',
  'menu.unarchive': '取消封存',
  'menu.delete': '刪除',
  'confirm.deleteRoomTitle': '要刪除這個對話嗎？',
  'confirm.deleteRoomBody': '「{title}」及其完整紀錄將被永久刪除。',
  'confirm.cancel': '取消',
  'confirm.fullAccessTitle': '要授予所有席位完整存取權嗎？',
  'confirm.fullAccessBody': '{n} 個已啟用的席位將可在未經核准的情況下執行 shell 指令並寫入檔案。',

  // Toasts
  'toast.nothingToCopy': '沒有可複製的內容',
  'toast.copied': '已複製{label}',
  'toast.clipboardBlocked': '剪貼簿存取受阻',
  'toast.chatForked': '已複製對話記錄',
  'toast.splitForked': '已複製記錄至並排檢視',
  'toast.unarchived': '已取消封存',
  'toast.archived': '已封存',
  'toast.deleted': '已刪除對話',
  'toast.stopped': '已停止執行',
  'composer.cancelledBeforeSend': '已在傳送前停止。',

  // Banners
  'banner.notice': '提示：',

  // Composer & Mention Bar
  'composer.placeholder':
    '傳送給所有人 — /goal、/plan、/review … 或 @neon / @codex / @claude / @hermes …（Enter 傳送）',
  'composer.commandsChip': '/ 指令',
  'composer.commandsTitle': '斜線指令（/goal、/plan、/grill-me、/compact、/review、/boost …）',
  'composer.allChip': '@全部',
  'composer.effortTitle': '快速切換所有啟用席位的思考強度（xhigh 可能耗時數分鐘）',
  'composer.effortMixed': '混合',
  'composer.autoTitle': '自動駕駛模式：關閉（單輪）、直到共識（討論至達成共識）、直到完成（持續執行，遇阻礙自動討論）',
  'composer.autoOff': '自動：關',
  'composer.autoConsensus': '自動：達共識',
  'composer.autoComplete': '自動：至完成',
  'composer.ctxCompacted': '已壓縮 ✓',
  'composer.ctxReported': '上次回報的上下文視窗：{tokens} 個詞元',
  'composer.compactTooltip': '@{seat} 的上下文用量 — 點擊執行 /compact',
  'composer.send': '傳送',
  'composer.sending': '傳送中…',
  'composer.stop': '停止',
  'composer.stopping': '停止中…',
  'composer.discuss': '⇄ 互相討論',
  'composer.discussTitle': '所有啟用中的供應商互相閱讀最新回覆並直接回應彼此',
  'composer.noOneActive': '尚無啟用成員',
  'composer.routeTargeted': '{slashTag}指定給 {names}（其餘成員同步閱讀）',
  'composer.routeGroup': '{slashTag}群組對話給 {names}',
  'composer.routeBusySuffix': ' · ⏳ {busy} 執行中（將自動排隊）',
  'composer.routeLiveSteerSuffix': ' · ⚡ 即時引導 {seat}',
  'composer.routeGoalSerialWarn': ' · ⏳ 共用資料夾將依序執行（/worktree enable 可平行）',
  'composer.routeQueuedNoteSuffix': ' · 📝 將附加為 {queued} 回合開始前的補充說明',
  'composer.slashGoalClear': '⚡ /goal clear（Codex thread/goal/clear）· ',
  'composer.slashGoal': '⚡ /goal（AGY 原生 + Codex thread/goal/set · 不限時）· ',
  'composer.slashCompact': '⚡ /compact（AGY 原生 + Codex thread/compact/start）· ',
  'composer.slashReview': '⚡ /review（Codex review/start + 全部）· ',
  'composer.slashBtw': '⚡ /btw（旁白提問 · 不中斷自動駕駛）· ',
  'composer.slashBtwIdle': '⚡ /btw（旁白提問）· ',
  'autopilot.continueBtn': '▶ 新增追問',
  'autopilot.replyBtn': '✎ 回覆',
  'autopilot.continuePrompt': '請從上一步已完成進度繼續執行剩餘工作。',
  'autopilot.continueConsensusPrompt': '請從上一個討論進度繼續，直到達成共識。',
  'autopilot.continueOffHint': '目前自動駕駛已關閉 — 將送出單輪接續訊息',

  // Messages & Live Cards
  'msg.you': '你',
  'msg.allTargets': '全部',
  'msg.charsK': '{k}k 字元',
  'msg.expand': '展開完整訊息 ▾',
  'msg.collapse': '收合訊息 ▴',
  'msg.thinkingPill': '思考：{effort}',
  'msg.showThinking': '顯示思考 / 推理過程',
  'msg.thinkingLive': '思考中（即時）…',
  'msg.pendingSending': '傳送中…',
  'msg.statusQueued': '排隊中',
  'msg.statusRunning': '執行中',
  'msg.statusStreaming': '串流中',
  'msg.statusStopping': '停止中…',
  'msg.statusCancelled': '已取消',
  'msg.statusInterrupted': '已中斷',
  'msg.statusError': '錯誤',
  'msg.partialCheckpoint': '部分進度（已中斷）',
  'msg.terminalErrorNotice': '執行結束（無回覆）',
  'msg.placeholderWorking': '處理中 / 等待串流回應…',
  'msg.placeholderQueued': '等待上一輪完成後自動開始…',
  'msg.steerPlaceholder': '即時引導 Codex（turn/steer）…',
  'msg.steerProviderPlaceholder': '即時引導 @{seat}…',
  'msg.steerBtn': '引導',
  'msg.queuedNotePlaceholder': '在回合開始前補充說明…',
  'msg.queuedNoteBtn': '預先補充',
  'msg.queuedNoteTag': '📝 預先補充',
  'msg.queuedNoteAdded': '已附加 @{seat} 的預先補充',
  'msg.steerSent': '已即時引導 @{seat}',
  'msg.draftMovedToComposer': '@{seat} 已開始執行 — 草稿已移至輸入框',

  // Markdown
  'md.imageFallback': '圖片',
  'md.activityLogSummary': '貼上的操作紀錄（共 {count} 步）',

  // Relative time
  'time.now': '剛剛',
  'time.min': '{n}分',
  'time.hour': '{n}時',
  'time.day': '{n}天',
  'time.month': '{n}月',

  // Errors & Auth
  'error.loadFailed': '載入失敗。',
  'error.mcpConnectFailed': 'MCP-App 主機連線失敗。',
  'auth.requiredTitle': '需要本機主機授權工作階段',
  'auth.requiredBody': '請從本機主機（Hermes 的 /concile 或 MCP 側邊欄）開啟 Concile 以建立綁定 Worker 的安全工作階段。',
  'auth.exchangeFailed': '一次性授權權杖已過期或已使用，請從本機主機重新開啟 Concile。',
  'recovery.title': '需要確認目標恢復（@{seat}）',
  'recovery.changedFiles': '偵測到變更檔案：{files}',
  'recovery.resumeBtn': '從檢查點繼續',
  'recovery.discardBtn': '放棄目標（保留檔案）',
  'recovery.resolvedToast': '已記錄恢復決定',
  'interaction.approvalTitle': '需要權限核准（@{seat}）',
  'interaction.userInputTitle': '需要補充輸入（@{seat}）',
  'interaction.approveBtn': '核准',
  'interaction.denyBtn': '拒絕',
  'interaction.submitBtn': '送出',
  'interaction.cancelBtn': '取消',
  'interaction.resolvedToast': '已傳送互動決定',
  'interaction.rewindTitle': '回溯確認 · 序號 #{seq}',
  'interaction.rewindScope': '範圍：{scope}',
  'interaction.rewindGitVerified': 'Git 基準已驗證（{head}）',
  'interaction.rewindGitUnverified': '未驗證 Git 基準 — 已停用檔案還原',
  'interaction.rewindChatOnlyBtn': '僅回溯對話',
  'interaction.rewindChatAndFilesBtn': '回溯對話與檔案',
  'interaction.handoverTitle': '交接確認 · @{source} → @{target}（{provider}）',
  'interaction.handoverObjective': '目標：{objective}',
  'interaction.handoverStep': '目前步驟：{step}',
  'interaction.handoverBudget': '剩餘預算：{budget}',
  'interaction.handoverPolicy': '目標權限：{policy}',
  'interaction.budgetUnlimited': '無上限',

  // Slash capabilities & badges
  'slash.exec.native': '原生',
  'slash.exec.concile': 'Concile',
  'slash.exec.prompt_template': '提示範本',
  'slash.exec.native_ui_only': '僅限原生介面',
  'slash.unavailable': '無法使用',
  'slash.nativeUiBlocked': '無法在無頭對話中執行：{hint}',
  'slash.unavailableBlocked': '指令目前無法使用：{reason}',
  'slash.collisionHint': '已與 /{name} 區分避免衝突',

  // Telemetry & Decisions
  'msg.recordDecisionBtn': '✓ 決策',
  'msg.recordDecisionTitle': '將此回覆摘要記錄為房間決策',
  'msg.decisionBadge': '決策',
  'msg.decisionRecordedToast': '已記錄決策',
  'telemetry.tokens': '{count} tok',
  'telemetry.inOutTokens': '輸入 {in} / 輸出 {out} tok',
  'telemetry.diff': '± 變更',
  'telemetry.diffFiles': '± {count} 個檔案',
  'telemetry.plan': '☰ 計畫',
  'telemetry.planSteps': '☰ {count} 步驟',

  // Attachments
  'composer.attachChip': '📎 + 附件',
  'composer.attachTitle': '上傳檔案附件到此對話房間',
  'attachment.uploadedToast': '已附加 {name}',
  'attachment.deletedToast': '已移除附件',
  'attachment.deleteTitle': '移除附件',
  'attachment.defaultName': '附件',
  'attachment.unknownType': '檔案',
  'attachment.include': '在本則訊息中附上 {name}',
  'attachment.tooLarge': '檔案超過 10 MiB 附件大小限制',
  'attachment.readError': '無法讀取所選檔案',

  // Worktrees & Workflows
  'worktree.label': 'Worktrees',
  'worktree.filesCount': '{count} 個檔案',
  'worktree.clean': '乾淨',
  'worktree.dirty': '已修改',
  'worktree.previewPatchBtn': '預覽補丁',
  'worktree.pruneCleanBtn': '清理乾淨區',
  'worktree.prunedToast': '已清理 {pruned} 個乾淨工作樹（略過 {skipped} 個未提交）',
  'worktree.previewTitle': '補丁預覽 · @{seat}',
  'worktree.baseCommit': '基準 {commit}',
  'worktree.canApplyYes': '可安全套用',
  'worktree.canApplyNo': '衝突 / 受阻',
  'worktree.noChanges': '（無變更）',
  'worktree.testPassed': '測試通過',
  'worktree.testFailed': '測試失敗',
  'worktree.testUnknown': '此修補程式尚無測試結果',
  'worktree.confirmApply': '套用此修補程式',
  'worktree.closePreview': '關閉',
  'worktree.filesHeading': '{count} 個檔案，{flagged} 個已標記',
  'worktree.fileNotShown': '不在預覽中',
  'worktree.risk.ci': 'CI／自動化',
  'worktree.risk.dotfile': '隱藏檔',
  'worktree.risk.exec': '可執行',
  'worktree.risk.symlink': '符號連結',
  'worktree.risk.binary': '二進位',
  'worktree.truncClient': '已截斷：顯示 {shown}／{total} 字元，全部顯示後才能套用。',
  'worktree.showFull': '全部顯示',
  'worktree.truncServer': '伺服器已截斷：{bytes} 位元組僅含 {shown} 字元，無法完整審閱。',
  'worktree.applyUnreviewed': '仍要套用（未完整審閱）…',
  'worktree.confirmUnreviewed': '確認套用 {bytes} 位元組未審閱內容',
  'workflow.label': '工作流',
  'workflow.resume': '繼續',
  'workflow.verify': '驗證',
  'workflow.handoverEvidence': '差異 {diff} · 測試 {tests}',
  'workflow.stepProgress': '步驟 {current}/{total}',
  'workflow.verdict': '驗證：{verdict}',
  'dialog.close': '關閉',
  'search.open': '搜尋訊息（Ctrl/⌘+K）',
  'search.title': '搜尋訊息',
  'search.placeholder': '關鍵字或「完整片語」（用 " 括住）',
  'search.scopeRoom': '僅限此聊天',
  'search.searching': '搜尋中…',
  'search.noHits': '沒有符合的結果。',
  'search.resultsCount': '已顯示 {count} 筆結果。',
  'search.more': '載入更多',
  'search.hitMeta': '{room} · @{seat} · {age}',
  'search.notLoaded': '此訊息早於已載入的歷史紀錄（最近 150 則）。',
  'menu.exportRoom': '匯出（JSON）',
  'roomio.import': '匯入聊天（JSON 匯出檔）',
  'roomio.exporting': '匯出中… {percent}%',
  'roomio.exported': '已匯出聊天（{kib} KiB）。',
  'roomio.changedDuringExport': '匯出期間聊天內容有變動，請重新匯出。',
  'roomio.hashMismatch': '匯出失敗：下載的資料與其 SHA-256 檢查碼不符。',
  'roomio.verifyUnavailable': '匯出失敗：此瀏覽器無法驗證下載內容（不支援 WebCrypto）。',
  'roomio.downloadUnsupported': '此主機無法儲存檔案。請在瀏覽器（HTTP 模式）開啟 Concile 以匯出。',
  'roomio.downloadRefused': '匯出未儲存：主機拒絕或取消了下載。',
  'roomio.fileTooLarge': '檔案超過 {mib} MiB 的匯入上限。',
  'roomio.importing': '匯入中…',
  'roomio.imported': '已匯入為新的唯讀聊天。',
  'notify.title': 'Concile',
  'notify.toggle': '回合結束或需要輸入時發送瀏覽器通知',
  'notify.enabled': '已開啟瀏覽器通知。',
  'notify.disabled': '已關閉瀏覽器通知；應用程式內通知仍會顯示。',
  'notify.blocked': '此處已封鎖瀏覽器通知；應用程式內通知仍會顯示。',
  'notify.turnEnded': '回合已結束：{room}',
  'notify.waiting': '@{seat} 正在等待你在「{room}」中的決定',
  'a11y.sidebar': '對話',
  'a11y.transcript': '對話紀錄',
  'a11y.liveZone': '進行中的回覆',
  'a11y.slashCommands': '斜線指令',
  'a11y.composer': '訊息',
  'a11y.layout': '版面配置',
  'a11y.seatStatus': '@{seat}：{status}',
  'a11y.newReply': '@{seat} 有新回覆',
  'a11y.newReplies': '{count} 則新回覆',
  'a11y.newNote': '附註：{text}',
  'costs.open': '用量與費用',
  'costs.title': '用量與費用 · {room}',
  'costs.scope': '依本對話已載入的 {count} 則訊息加總。',
  'costs.empty': '尚無含用量資料的回覆。',
  'costs.bySeat': '依席位',
  'costs.byInstance': '依執行個體',
  'costs.unknownInstance': '未知的執行個體',
  'costs.seat': '席位',
  'costs.instance': '執行個體',
  'costs.turns': '回覆',
  'costs.input': '輸入 token',
  'costs.output': '輸出 token',
  'costs.total': '總 token',
  'costs.cost': '費用',
  'costs.sum': '合計',
  'costs.unpriced': '{count} 則回覆未回報費用（未計入）。',
  'diff.mode': '差異檢視',
  'diff.inline': '內嵌',
  'diff.split': '並排',
  'diff.collapseAll': '全部收合',
  'diff.expandAll': '全部展開',
  'diff.largeFile': '大型：{lines} 行',
  'diff.largeCollapsed': '{count} 個大型檔案已收合：展開後才能套用',
};

const DE: Record<UiKey, string> = {
  // Sidebar & Shell
  'sidebar.projects': 'Projekte',
  'sidebar.newChatTitle': 'Neuer Concile-Chat',
  'sidebar.version': 'Concile v{version}',
  'sidebar.pinned': 'Angepinnt',
  'sidebar.generalNoProject': 'Allgemein (ohne Projekt)',
  'sidebar.noProjectTooltip': 'Chats ohne Projektordner',
  'sidebar.newConvInProject': 'Neuer Chat in {project}',
  'sidebar.noConversations': 'Noch keine Chats',
  'sidebar.archiveCount': 'Archiv ({count})',
  'sidebar.unread': 'Ungelesen',
  'sidebar.agentsWorking': 'Agenten arbeiten…',
  'sidebar.actions': 'Aktionen',
  'sidebar.newMultiChatTitle': 'Neuer Multi-Chat',

  // Empty state & canvas
  'empty.title': 'Concile Multi-Provider Chat',
  'empty.bodyHtml':
    'Wähle oben dein Projekt, Provider, Modelle &amp; Thinking. Schreib normal für den <strong>Gruppenchat</strong> – oder nutze <code>@neon</code>, <code>@codex</code>, <code>@claude</code>, <code>@hermes</code> für gezielte Antworten (alle anderen lesen automatisch mit).',
  'canvas.jumpBottom': '↓ Aktuelle Ausgabe',
  'canvas.pathCopied': 'Pfad kopiert: {path}',

  // Header
  'header.toggleSidebar': 'Chat-Liste ein-/ausblenden',
  'header.editTitle': 'Chat-Titel bearbeiten',
  'header.wsPlaceholder': '/pfad/zu/mein-projekt',
  'header.ok': 'OK',
  'header.chooseProject': '📁 Projekt wählen…',
  'header.customPath': '✎ Eigenen Pfad eingeben…',
  'header.accessAllTitle': 'Zugriffsmodus für alle Provider im Chat',
  'header.accessRead': 'Lesen',
  'header.accessEdit': 'Edit',
  'header.accessFull': '⚡ Turbo / Full',
  'header.layoutStream': 'Chat',
  'header.layoutSplit': 'Spalten',
  'header.providersOpen': '⚙ Provider ▲',
  'header.providersClosed': '⚙ Provider ▼',
  'header.languageTitle': 'Sprache (EN / 繁體中文 / DE)',

  // Provider Config Panel
  'provider.removeSeat': 'Teilnehmer entfernen',
  'provider.labelProvider': 'Provider',
  'provider.labelModel': 'Modell',
  'provider.labelThinking': 'Thinking',
  'provider.labelAccess': 'Zugriff',
  'provider.roomModeTitle': 'Multi-Seat-Ausführung im gemeinsamen Ordner (ohne Worktrees)',
  'provider.roomModeParallel': '⚡ Parallel',
  'provider.roomModeSerial': '🔒 Seriell',
  'provider.mcpTitle': 'MCP-Regeln für untergeordnete Seats · Serververbindungen ungeprüft',
  'provider.mcpLean': '🪶 Lean MCPs',
  'provider.mcpFull': '🔌 Full MCPs',
  'provider.autoCompactTitle': 'Concile darf ab der eingestellten Schwelle komprimieren (Standard 75 %)',
  'provider.autoCompactOn': '🗜 Auto-Compact',
  'provider.autoCompactOff': '🗜 Compact: Manuell',
  'provider.autoRoundsTitle': 'Rundenlimit ab dem nächsten Autopilot-Start. Auch bei ∞ stoppt der Autopilot bei Stillstand.',
  'provider.autoRoundsOption': 'Nächster Lauf · max. {n} R',
  'provider.autoRoundsUnlimited': 'Nächster Lauf · ∞ Runden',
  'provider.hermesProfileDefault': 'Profil-Default ({profile})',
  'provider.hermesGroupProfiles': 'Profile',
  'provider.renameHandleTitle': 'Klicken zum Umbenennen von @handle (leer = automatisch nach Modell)',
  'provider.handleLockedTitle': 'Gesperrt, solange ein Run, Goal, Workflow, Approval oder Worktree aktiv ist',
  'provider.handleDuplicate': '@{handle} wird in diesem Raum bereits verwendet',
  'provider.handleInvalid': 'Ungültiges oder reserviertes @handle',
  'provider.addModel': '+ Weiteres Modell hinzufügen',
  'provider.reloadCatalog': '↻ Modelle & Projekte laden',
  'instance.section': 'Provider-Instanzen ({count})',
  'instance.loading': 'Provider-Instanzen werden geladen …',
  'instance.default': 'Standard',
  'instance.status.ready': 'Bereit',
  'instance.status.disabled': 'Deaktiviert',
  'instance.status.unavailable': 'Nicht verfügbar: {reason}',
  'instance.enable': '{label} aktivieren',
  'instance.edit': 'Bearbeiten',
  'instance.editTitle': 'Instanz {id} bearbeiten',
  'instance.delete': 'Löschen',
  'instance.deleteTitle': 'Instanz {id} löschen?',
  'instance.deleteLabel': 'Instanz {id} löschen',
  'instance.deleteBody': 'Seats, die sie nutzen, sind nicht verfügbar, bis du eine andere Instanz wählst.',
  'instance.deleted': 'Instanz {id} gelöscht',
  'instance.new': '+ Neue Instanz',
  'instance.newTitle': 'Neue Provider-Instanz',
  'instance.save': 'Speichern',
  'instance.cancel': 'Abbrechen',
  'instance.saved': 'Instanz {id} gespeichert',
  'instance.compactHybrid': 'Hybrid',
  'instance.compactProvider': 'Nur Anbieter',
  'instance.ctxDefault': 'Anbieterstandard',
  'instance.ctxOverride': 'Modellregel {n}',
  'instance.ctxModel': 'Exakte Modell-ID',
  'instance.ctxWindow': 'Angefragtes Fenster (Tokens)',
  'instance.ctxCodexHint': 'Codex bestimmt das nutzbare Fenster. Geladene Threads übernehmen die neue Anfrage erst nach einem Neustart des Codex app-server.',
  'instance.ctxAgyHint': 'Dieses Limit beeinflusst nur, wann Concile kompaktiert. Das Antigravity-Fenster lässt sich damit nicht vergrößern.',
  'instance.ctxBudget': 'Lokales Limit (Tokens)',
  'instance.ctxAuto': 'Automatisch',
  'instance.ctxPercent': 'Kompaktieren bei (%)',
  'instance.ctxActive': 'Aktive Tokens (0 = aus)',
  'instance.ctxRemove': 'Regel entfernen',
  'instance.ctxAdd': 'Modellregel hinzufügen',
  'instance.ctxInvalid': 'Eindeutige Modell-ID mit 1–256 Zeichen ohne Leerzeichen eingeben.',
  'instance.ctxRange': 'Ganze Zahl von {min} bis {max} eingeben.',
  'instance.ctxLimit': 'Maximal {max} Profile einschließlich Standard.',
  'instance.compactConcile': 'Concile-Grenzwert',
  'instance.defaultLocked': 'Standardinstanz: nur Label und Aktivierung sind änderbar. Für eine andere Konfiguration eine weitere Instanz anlegen.',
  'instance.field.id': 'Instanz-ID',
  'instance.field.driver': 'Treiber',
  'instance.field.label': 'Label',
  'instance.driver.openai_http': 'OpenAI-kompatibles HTTP',
  'instance.env': 'Umgebungs-Overlay',
  'instance.envName': 'Variablenname',
  'instance.envKind': 'Art',
  'instance.envValue': 'Wert',
  'instance.envRef': 'Referenz',
  'instance.envAdd': '+ Variable',
  'instance.envRemove': 'Variable {name} entfernen',
  'instance.refHint': 'Geheimnisse (Namen mit key, token, secret, password, passwd, credential) nur als Referenz: env:NAME oder keychain:SERVICE:ACCOUNT.',
  'instance.err.id': 'Instanz-ID: 1–48 Zeichen, Kleinbuchstaben, Ziffern, - und _, beginnend mit Buchstabe oder Ziffer.',
  'instance.err.idTaken': 'Instanz-ID {id} existiert bereits.',
  'instance.err.required': '{field} ist erforderlich.',
  'instance.err.url': '{field} muss mit http:// oder https:// beginnen.',
  'instance.err.secretRef': '{name} ist geheim: Referenz eingeben (env:NAME oder keychain:SERVICE:ACCOUNT), keinen Wert.',
  'instance.err.ref': '{name}: Eine Referenz muss env:NAME oder keychain:SERVICE:ACCOUNT sein.',
  'instance.err.header': 'Header-Zeilen brauchen die Form Name: Wert.',
  'instance.err.secretHeader': 'Header {name} sieht wie ein Zugangsdatum aus; das Secret gehört in die API-Schlüssel-Referenz.',
  'instance.err.envName': 'Variablennamen müssen [A-Za-z_][A-Za-z0-9_]* entsprechen.',
  'instance.err.envInternal': '{name}: Interne CONCILE_*-Variablen sind pro Instanz nicht setzbar.',
  'instance.err.envDup': '{name} ist doppelt definiert.',
  'instance.err.envMax': 'Höchstens {max} Variablen.',
  'instance.seatLabel': 'Instanz',
  'instance.seatDefault': '{label} (Standard)',
  'instance.err.redacted': '{name}: Der gespeicherte Wert sieht wie ein Geheimnis aus und wird nicht angezeigt; gib eine Referenz ein (env:NAME oder keychain:SERVICE:ACCOUNT) oder entferne die Variable.',
  'instance.err.number': '{field} muss eine Zahl sein.',
  'instance.modelsProblem': 'Modelle: {reason}',
  'provider.name.antigravity': 'Antigravity (Gemini / Claude)',
  'provider.name.codex': 'ChatGPT / Codex',
  'provider.name.claude': 'Claude Code',
  'provider.name.hermes': 'Hermes Agent',
  'provider.name.opencode': 'OpenCode (ACP)',
  'provider.name.pi': 'Pi Coding Agent (RPC)',
  'provider.name.acp': 'ACP-Agent',
  'provider.name.hermes_acp': 'Hermes (ACP)',

  // Access mode labels
  'access.plan': 'Plan',
  'access.planReadOnly': 'Plan (Read-Only)',
  'access.readOnly': 'Read-Only',
  'access.safeReadOnly': 'Read-Only (nicht verfügbar)',
  'ctx.fetch': '@{seat} · Lücke #{seq} nachliefern',
  'ctx.queued': '@{seat} · #{seq} vorgemerkt',
  'ctx.next': 'Im nächsten regulären Chat, soweit das Budget reicht. Es fehlen die Bereiche {ranges} von {count} Zeichen.',
  'ctx.accept': '@{seat} · Ziel als erreicht bestätigen',
  'ctx.unloaded': 'Beitrag außerhalb des geladenen Verlaufs.',
  'ctx.excerpt': '@{seat} erhielt #{seq} · {ranges} von {count}',
  'ctx.progress': 'Fortschritt vor {age} s',
  'ctx.wait': '@{source} → @{seat} · {age} s',
  'ctx.check': 'Prüfung in {n} s',
  'ctx.elapsed': 'Wartefrist abgelaufen',
  'ctx.repeat': 'Mehrere Statuszeilen. Turn läuft noch.',
  'ctx.request': 'Angefordert {value} · unbestätigt',
  'ctx.dirs': 'Zusatzpfade übermittelt · {n}',
  'ctx.isolated': 'Isolierte Nebenfrage',
  'ctx.fork': 'Nativer Fork',
  'ctx.uncertain': 'Kosten unklar',
  'access.acceptEdits': 'Änderungen erlauben · Tools ggf. freigeben',
  'access.workspaceWrite': 'Workspace Write',
  'access.workspaceEdit': 'Workspace Edit (nicht verfügbar)',
  'access.turboMode': 'Turbo Mode',
  'access.fullAccess': 'Full Access',
  'access.fullAccessYolo': 'Full Access (Yolo)',
  'access.unavailable': 'Nicht verfügbar',
  'policy.blockedHint': 'Blockiert: {reason}',
  'policy.switchModeBtn': 'Auf {mode} wechseln',

  // Context Menu (8-item)
  'menu.rename': 'Umbenennen',
  'menu.pin': 'Anpinnen',
  'menu.unpin': 'Lösen',
  'menu.markUnread': 'Als ungelesen markieren',
  'menu.markRead': 'Als gelesen markieren',
  'menu.copy': 'Kopieren',
  'menu.copyTranscript': 'Transkript (Markdown)',
  'menu.copyTranscriptLabel': 'Transkript',
  'menu.copyLastRound': 'Letzte Runde',
  'menu.copyProjectPath': 'Projektpfad',
  'menu.copyRoomId': 'Room-ID',
  'menu.split': 'Spalten / Fork',
  'menu.switchToStream': 'Chat-Ansicht (Stream)',
  'menu.switchToSplit': 'Spalten-Ansicht (Split)',
  'menu.forkStream': 'Verlauf kopieren → Chat',
  'menu.forkSplit': 'Verlauf kopieren → Spalten',
  'menu.stop': 'Stopp',
  'menu.archive': 'Archivieren',
  'menu.unarchive': 'Dearchivieren',
  'menu.delete': 'Löschen',
  'confirm.deleteRoomTitle': 'Diesen Chat löschen?',
  'confirm.deleteRoomBody': '„{title}“ und der gesamte Verlauf werden endgültig gelöscht.',
  'confirm.cancel': 'Abbrechen',
  'confirm.fullAccessTitle': 'Allen Sitzen Vollzugriff gewähren?',
  'confirm.fullAccessBody': '{n} aktive(r) Sitz(e) dürfen dann ohne Rückfrage Shell-Befehle ausführen und Dateien schreiben.',

  // Toasts
  'toast.nothingToCopy': 'Nichts zum Kopieren vorhanden',
  'toast.copied': '{label} kopiert',
  'toast.clipboardBlocked': 'Zwischenablage blockiert',
  'toast.chatForked': 'Chatverlauf kopiert',
  'toast.splitForked': 'Verlauf in Spaltenansicht kopiert',
  'toast.unarchived': 'Aus Archiv geholt',
  'toast.archived': 'Archiviert',
  'toast.deleted': 'Chat gelöscht',
  'toast.stopped': 'Lauf gestoppt',
  'composer.cancelledBeforeSend': 'Vor dem Senden gestoppt.',

  // Banners
  'banner.notice': 'Hinweis:',

  // Composer & Mention Bar
  'composer.placeholder':
    'Nachricht an alle – /goal, /plan, /review … oder @neon / @codex / @claude / @hermes … (Enter = Senden)',
  'composer.commandsChip': '/ Befehle',
  'composer.commandsTitle': 'Slash-Befehle (/goal, /plan, /grill-me, /compact, /review, /boost …)',
  'composer.allChip': '@alle',
  'composer.effortTitle': 'Thinking-Stufe für alle aktiven Seats schnell umschalten (xhigh kann Minuten dauern)',
  'composer.effortMixed': 'gemischt',
  'composer.autoTitle': 'Autopilot: Aus (1 Runde), Einigkeit (diskutiert bis Einigkeit), Bis Fertig (arbeitet weiter + Zwischen-Diskussion bei Blocker)',
  'composer.autoOff': 'Auto: Aus',
  'composer.autoConsensus': 'Auto: Einigkeit',
  'composer.autoComplete': 'Auto: Bis Fertig',
  'composer.ctxCompacted': 'Kompaktiert ✓',
  'composer.ctxReported': 'Zuletzt gemeldetes Kontextfenster: {tokens} Tokens',
  'composer.compactTooltip': 'Kontext-Auslastung von @{seat} — Klick führt /compact aus',
  'composer.send': 'Senden',
  'composer.sending': 'Sende…',
  'composer.stop': 'Stopp',
  'composer.stopping': 'Stoppe…',
  'composer.discuss': '⇄ Diskutieren',
  'composer.discussTitle': 'Alle aktiven Provider lesen die letzten Antworten der anderen und reagieren direkt aufeinander',
  'composer.noOneActive': 'niemand aktiv',
  'composer.routeTargeted': '{slashTag}Gezielt an {names} (andere lesen mit)',
  'composer.routeGroup': '{slashTag}Gruppenchat an {names}',
  'composer.routeBusySuffix': ' · ⏳ {busy} arbeitet noch (wird eingereiht)',
  'composer.routeLiveSteerSuffix': ' · ⚡ steuert {seat} live',
  'composer.routeGoalSerialWarn': ' · ⏳ seriell im gemeinsamen Ordner (/worktree enable für parallel)',
  'composer.routeQueuedNoteSuffix': ' · 📝 wird als Hinweis vor Turn-Start an {queued} angehängt',
  'composer.slashGoalClear': '⚡ /goal clear (Codex thread/goal/clear) · ',
  'composer.slashGoal': '⚡ /goal (AGY nativ + Codex thread/goal/set · unbegrenzt) · ',
  'composer.slashCompact': '⚡ /compact (AGY nativ + Codex thread/compact/start) · ',
  'composer.slashReview': '⚡ /review (Codex review/start + alle) · ',
  'composer.slashBtw': '⚡ /btw (Seitenfrage · unterbricht Autopilot nicht) · ',
  'composer.slashBtwIdle': '⚡ /btw (Seitenfrage) · ',
  'autopilot.continueBtn': '▶ Neue Anschlussfrage',
  'autopilot.replyBtn': '✎ Antworten',
  'autopilot.continuePrompt': 'Bitte nahtlos am letzten abgeschlossenen Stand weitermachen und die offenen Schritte umsetzen.',
  'autopilot.continueConsensusPrompt': 'Bitte die Diskussion am letzten Stand fortsetzen und auf eine gemeinsame Einigung hinarbeiten.',
  'autopilot.continueOffHint': 'Autopilot ist derzeit aus — sendet eine einzelne Anschlussrunde',

  // Messages & Live Cards
  'msg.you': 'Du',
  'msg.allTargets': 'Alle',
  'msg.charsK': '{k}k Zeichen',
  'msg.expand': 'Vollständige Nachricht ausklappen ▾',
  'msg.collapse': 'Nachricht einklappen ▴',
  'msg.thinkingPill': 'Thinking: {effort}',
  'msg.showThinking': 'Thinking / Reasoning anzeigen',
  'msg.thinkingLive': 'Thinking (live)…',
  'msg.pendingSending': 'wird gesendet…',
  'msg.statusQueued': 'wartet (eingereiht)',
  'msg.statusRunning': 'läuft',
  'msg.statusStreaming': 'streamt',
  'msg.statusStopping': 'stoppt…',
  'msg.statusCancelled': 'abgebrochen',
  'msg.statusInterrupted': 'unterbrochen',
  'msg.statusError': 'Fehler',
  'msg.partialCheckpoint': 'Teilfortschritt (unterbrochen)',
  'msg.terminalErrorNotice': 'Ausführung fehlgeschlagen / unterbrochen',
  'msg.placeholderWorking': 'Arbeitet / wartet auf Stream…',
  'msg.placeholderQueued': 'Wartet sauber auf den Abschluss des vorherigen Turns…',
  'msg.steerPlaceholder': 'Live-Steer an Codex (turn/steer)…',
  'msg.steerProviderPlaceholder': 'Live-Steer an @{seat}…',
  'msg.steerBtn': 'Steer',
  'msg.queuedNotePlaceholder': 'Hinweis vor Turn-Start mitgeben…',
  'msg.queuedNoteBtn': 'Merken',
  'msg.queuedNoteTag': '📝 Vorgemerkter Hinweis',
  'msg.queuedNoteAdded': 'Hinweis für @{seat} vorgemerkt',
  'msg.steerSent': 'Live-Steer an @{seat} gesendet',
  'msg.draftMovedToComposer': '@{seat} gestartet — Entwurf ins Eingabefeld verschoben',

  // Markdown
  'md.imageFallback': 'Bild',
  'md.activityLogSummary': 'Eingefügtes Aktivitäten-Protokoll ({count} Schritte)',

  // Relative time
  'time.now': 'jetzt',
  'time.min': '{n}m',
  'time.hour': '{n}h',
  'time.day': '{n}d',
  'time.month': '{n}mo',

  // Errors & Auth
  'error.loadFailed': 'Laden fehlgeschlagen.',
  'error.mcpConnectFailed': 'MCP-App Host-Verbindung fehlgeschlagen.',
  'auth.requiredTitle': 'Lokale Host-Sitzung erforderlich',
  'auth.requiredBody': 'Öffne Concile über deinen lokalen Host (/concile in Hermes oder MCP-Sidebar), um eine Worker-gebundene Web-Sitzung herzustellen.',
  'auth.exchangeFailed': 'Einmal-Capability abgelaufen oder bereits verwendet. Öffne Concile erneut über deinen lokalen Host.',
  'recovery.title': 'Goal-Recovery erforderlich (@{seat})',
  'recovery.changedFiles': 'Beobachtete Dateien: {files}',
  'recovery.resumeBtn': 'Ab Checkpoint fortsetzen',
  'recovery.discardBtn': 'Goal verwerfen (Dateien behalten)',
  'recovery.resolvedToast': 'Recovery-Entscheidung gespeichert',
  'interaction.approvalTitle': 'Freigabe erforderlich (@{seat})',
  'interaction.userInputTitle': 'Rückfrage (@{seat})',
  'interaction.approveBtn': 'Freigeben',
  'interaction.denyBtn': 'Ablehnen',
  'interaction.submitBtn': 'Absenden',
  'interaction.cancelBtn': 'Abbrechen',
  'interaction.resolvedToast': 'Entscheidung übermittelt',
  'interaction.rewindTitle': 'Rückspul-Bestätigung · Seq #{seq}',
  'interaction.rewindScope': 'Umfang: {scope}',
  'interaction.rewindGitVerified': 'Git-Basis verifiziert ({head})',
  'interaction.rewindGitUnverified': 'Keine verifizierte Git-Basis – Dateiwiederherstellung deaktiviert',
  'interaction.rewindChatOnlyBtn': 'Nur Chat zurückspulen',
  'interaction.rewindChatAndFilesBtn': 'Chat & Dateien zurückspulen',
  'interaction.handoverTitle': 'Übergabe-Bestätigung · @{source} → @{target} ({provider})',
  'interaction.handoverObjective': 'Ziel: {objective}',
  'interaction.handoverStep': 'Offener Schritt: {step}',
  'interaction.handoverBudget': 'Restbudget: {budget}',
  'interaction.handoverPolicy': 'Ziel-Policy: {policy}',
  'interaction.budgetUnlimited': 'unbegrenzt',

  // Slash capabilities & badges
  'slash.exec.native': 'Nativ',
  'slash.exec.concile': 'Concile',
  'slash.exec.prompt_template': 'Prompt-Vorlage',
  'slash.exec.native_ui_only': 'Nur native UI',
  'slash.unavailable': 'Nicht verfügbar',
  'slash.nativeUiBlocked': 'Im Headless-Chat nicht ausführbar: {hint}',
  'slash.unavailableBlocked': 'Befehl nicht verfügbar: {reason}',
  'slash.collisionHint': 'Disambiguiert von /{name}',

  // Telemetry & Decisions
  'msg.recordDecisionBtn': '✓ Entscheidung',
  'msg.recordDecisionTitle': 'Zusammenfassung dieser Antwort als Raum-Entscheidung festhalten',
  'msg.decisionBadge': 'Entscheidung',
  'msg.decisionRecordedToast': 'Entscheidung gespeichert',
  'telemetry.tokens': '{count} Tok',
  'telemetry.inOutTokens': 'In {in} / Out {out} Tok',
  'telemetry.diff': '± Diff',
  'telemetry.diffFiles': '± {count} Dateien',
  'telemetry.plan': '☰ Plan',
  'telemetry.planSteps': '☰ {count} Schritte',

  // Attachments
  'composer.attachChip': '📎 + Anhang',
  'composer.attachTitle': 'Dateianhang in diesen Raum hochladen',
  'attachment.uploadedToast': 'Angehängt: {name}',
  'attachment.deletedToast': 'Anhang entfernt',
  'attachment.deleteTitle': 'Anhang entfernen',
  'attachment.defaultName': 'Anhang',
  'attachment.unknownType': 'Datei',
  'attachment.include': '{name} mit dieser Nachricht senden',
  'attachment.tooLarge': 'Datei überschreitet das 10-MiB-Anhanglimit',
  'attachment.readError': 'Ausgewählte Datei konnte nicht gelesen werden',

  // Worktrees & Workflows
  'worktree.label': 'Worktrees',
  'worktree.filesCount': '{count} Dateien',
  'worktree.clean': 'sauber',
  'worktree.dirty': 'geändert',
  'worktree.previewPatchBtn': 'Patch-Vorschau',
  'worktree.pruneCleanBtn': 'Saubere bereinigen',
  'worktree.prunedToast': '{pruned} saubere Worktree(s) bereinigt ({skipped} geänderte übersprungen)',
  'worktree.previewTitle': 'Patch-Vorschau · @{seat}',
  'worktree.baseCommit': 'Basis {commit}',
  'worktree.canApplyYes': 'sauber anwendbar',
  'worktree.canApplyNo': 'Konflikt / blockiert',
  'worktree.noChanges': '(keine Änderungen)',
  'worktree.testPassed': 'Tests bestanden',
  'worktree.testFailed': 'Tests fehlgeschlagen',
  'worktree.testUnknown': 'Kein Testnachweis für diesen Patch',
  'worktree.confirmApply': 'Diesen Patch übernehmen',
  'worktree.closePreview': 'Schließen',
  'worktree.filesHeading': '{count} Dateien, {flagged} markiert',
  'worktree.fileNotShown': 'nicht in Vorschau',
  'worktree.risk.ci': 'CI/Automatisierung',
  'worktree.risk.dotfile': 'Dotfile',
  'worktree.risk.exec': 'ausführbar',
  'worktree.risk.symlink': 'Symlink',
  'worktree.risk.binary': 'binär',
  'worktree.truncClient': 'Gekürzt: {shown} von {total} Zeichen. Zum Übernehmen alles anzeigen.',
  'worktree.showFull': 'Alles anzeigen',
  'worktree.truncServer': 'Vom Server gekürzt: {shown} Zeichen von {bytes} Byte; nicht voll prüfbar.',
  'worktree.applyUnreviewed': 'Trotzdem übernehmen (nicht voll geprüft)…',
  'worktree.confirmUnreviewed': 'Bestätigen: {bytes} ungeprüfte Byte übernehmen',
  'workflow.label': 'Workflow',
  'workflow.resume': 'Fortsetzen',
  'workflow.verify': 'Prüfen',
  'workflow.handoverEvidence': 'Diff {diff} · Tests {tests}',
  'workflow.stepProgress': 'Schritt {current}/{total}',
  'workflow.verdict': 'Prüfer: {verdict}',
  'dialog.close': 'Schließen',
  'search.open': 'Nachrichten suchen (Strg/⌘+K)',
  'search.title': 'Nachrichten suchen',
  'search.placeholder': 'Wörter oder "genaue Phrase"',
  'search.scopeRoom': 'Nur dieser Chat',
  'search.searching': 'Suche läuft…',
  'search.noHits': 'Keine Treffer.',
  'search.resultsCount': '{count} Treffer angezeigt.',
  'search.more': 'Mehr laden',
  'search.hitMeta': '{room} · @{seat} · {age}',
  'search.notLoaded': 'Diese Nachricht ist älter als der geladene Verlauf (letzte 150 Nachrichten).',
  'menu.exportRoom': 'Exportieren (JSON)',
  'roomio.import': 'Chat importieren (JSON-Export)',
  'roomio.exporting': 'Export läuft… {percent} %',
  'roomio.exported': 'Chat exportiert ({kib} KiB).',
  'roomio.changedDuringExport': 'Der Chat hat sich während des Exports geändert. Bitte erneut exportieren.',
  'roomio.hashMismatch': 'Export fehlgeschlagen: Die heruntergeladenen Daten passen nicht zu ihrer SHA-256-Prüfsumme.',
  'roomio.verifyUnavailable': 'Export fehlgeschlagen: Dieser Browser kann den Download nicht prüfen (kein WebCrypto).',
  'roomio.downloadUnsupported': 'Dieser Host kann keine Dateien speichern. Öffne Concile im Browser (HTTP-Modus), um zu exportieren.',
  'roomio.downloadRefused': 'Export nicht gespeichert: Der Host hat den Download abgelehnt oder abgebrochen.',
  'roomio.fileTooLarge': 'Die Datei überschreitet das Importlimit von {mib} MiB.',
  'roomio.importing': 'Import läuft…',
  'roomio.imported': 'Als neuer, schreibgeschützter Chat importiert.',
  'notify.title': 'Concile',
  'notify.toggle': 'Browser-Benachrichtigungen, wenn ein Zug endet oder eine Eingabe nötig ist',
  'notify.enabled': 'Browser-Benachrichtigungen an.',
  'notify.disabled': 'Browser-Benachrichtigungen aus; Hinweise in der App bleiben an.',
  'notify.blocked': 'Browser-Benachrichtigungen sind hier blockiert; Hinweise in der App bleiben an.',
  'notify.turnEnded': 'Zug beendet: {room}',
  'notify.waiting': '@{seat} wartet in {room} auf deine Entscheidung',
  'a11y.sidebar': 'Unterhaltungen',
  'a11y.transcript': 'Chatverlauf',
  'a11y.liveZone': 'Laufende Antworten',
  'a11y.slashCommands': 'Slash-Befehle',
  'a11y.composer': 'Nachricht',
  'a11y.layout': 'Layout',
  'a11y.seatStatus': '@{seat}: {status}',
  'a11y.newReply': 'Neue Antwort von @{seat}',
  'a11y.newReplies': '{count} neue Antworten',
  'a11y.newNote': 'Hinweis: {text}',
  'costs.open': 'Verbrauch und Kosten',
  'costs.title': 'Verbrauch und Kosten · {room}',
  'costs.scope': 'Summiert aus den {count} geladenen Nachrichten dieses Chats.',
  'costs.empty': 'Noch keine Antworten mit Verbrauchsdaten.',
  'costs.bySeat': 'Nach Sitz',
  'costs.byInstance': 'Nach Instanz',
  'costs.unknownInstance': 'Unbekannte Instanz',
  'costs.seat': 'Sitz',
  'costs.instance': 'Instanz',
  'costs.turns': 'Antworten',
  'costs.input': 'Eingabe-Tokens',
  'costs.output': 'Ausgabe-Tokens',
  'costs.total': 'Tokens gesamt',
  'costs.cost': 'Kosten',
  'costs.sum': 'Summe',
  'costs.unpriced': '{count} Antworten ohne gemeldete Kosten (nicht enthalten).',
  'diff.mode': 'Diff-Ansicht',
  'diff.inline': 'Inline',
  'diff.split': 'Nebeneinander',
  'diff.collapseAll': 'Alle einklappen',
  'diff.expandAll': 'Alle ausklappen',
  'diff.largeFile': 'groß: {lines} Zeilen',
  'diff.largeCollapsed': '{count} große Dateien eingeklappt: zum Anwenden aufklappen',
};

const withShared = (locale: Locale, table: Record<UiKey, string>): Record<MessageKey, string> => {
  const out: Record<string, string> = { ...table };
  for (const [key, texts] of Object.entries(SHARED)) out[key] = texts[locale];
  return out as Record<MessageKey, string>;
};

const CATALOGS: Record<Locale, Record<MessageKey, string>> = {
  en: withShared('en', EN),
  'zh-TW': withShared('zh-TW', ZH_TW),
  de: withShared('de', DE),
};

const SHARED_KEYS: ReadonlySet<string> = new Set(Object.keys(SHARED));
// </i18n-catalog>

/** True for a key of the shared catalog: the only message keys the UI renders when the server names them. */
export function isSharedKey(key: string): key is SharedKey {
  return SHARED_KEYS.has(key);
}

let activeLocale: Locale = readUrlLocale() || readStoredLocale() || detectBrowserLocale();

function applyDocumentLang(locale: Locale): void {
  try {
    if (typeof document !== 'undefined' && document.documentElement) {
      document.documentElement.lang = locale;
    }
  } catch {
    // Non-DOM environment
  }
}

applyDocumentLang(activeLocale);

export function getLocale(): Locale {
  return activeLocale;
}

export function setLocale(locale: Locale, persistLocal = true): Locale {
  activeLocale = locale;
  applyDocumentLang(locale);
  if (persistLocal) writeStoredLocale(locale);
  return activeLocale;
}

export function t(key: MessageKey, vars?: Record<string, string | number>): string {
  const table = CATALOGS[activeLocale] || CATALOGS.en;
  let template = table[key] ?? CATALOGS.en[key] ?? key;
  if (vars) {
    for (const [k, v] of Object.entries(vars)) {
      template = template.replaceAll(`{${k}}`, String(v));
    }
  }
  return template;
}

export function localizedProviderLabel(provider: string, fallback?: string): string {
  if (provider === 'antigravity') return t('provider.name.antigravity');
  if (provider === 'codex') return t('provider.name.codex');
  if (provider === 'claude') return t('provider.name.claude');
  if (provider === 'hermes_acp') return t('provider.name.hermes_acp');
  if (provider === 'hermes') return t('provider.name.hermes');
  if (provider === 'opencode') return t('provider.name.opencode');
  if (provider === 'pi') return t('provider.name.pi');
  if (provider === 'acp') return t('provider.name.acp');
  return fallback || provider;
}

export function localizedExecutionKind(kind?: string, fallback?: string): string {
  const k = (kind || '').toLowerCase();
  if (k === 'native') return t('slash.exec.native');
  if (k === 'concile') return t('slash.exec.concile');
  if (k === 'prompt_template') return t('slash.exec.prompt_template');
  if (k === 'native_ui_only') return t('slash.exec.native_ui_only');
  return fallback || kind || '';
}

export function localizedAccessModeOption(provider: string, modeId: string, fallback?: string): string {
  const m = (modeId || '').toLowerCase();
  if (m === 'read-only') {
    if (provider === 'claude') return t('access.planReadOnly');
    if (provider === 'hermes') return t('access.safeReadOnly');
    return t('access.readOnly');
  }
  if (m === 'workspace-edit') {
    if (provider === 'antigravity' || provider === 'claude' || provider === 'opencode' || provider === 'acp' || provider === 'hermes_acp') {
      return t('access.acceptEdits');
    }
    if (provider === 'hermes') return t('access.workspaceEdit');
    return t('access.workspaceWrite');
  }
  if (m === 'turbo' || m === 'full-access' || m === 'danger-full-access') {
    if (provider === 'antigravity') return t('access.turboMode');
    if (provider === 'hermes') return t('access.fullAccessYolo');
    return t('access.fullAccess');
  }
  return fallback || modeId;
}

export function localizedAccessBadge(provider: string, mode: string): string {
  const m = (mode || '').toLowerCase();
  if (m === 'unavailable') return t('access.unavailable');
  if (m === 'read-only') return provider === 'claude' ? t('access.plan') : t('access.readOnly');
  if (m === 'turbo' || m === 'full-access' || m === 'danger-full-access') {
    return provider === 'antigravity' ? t('access.turboMode') : t('access.fullAccess');
  }
  return provider === 'antigravity' || provider === 'claude' || provider === 'opencode' || provider === 'acp' || provider === 'hermes_acp'
    ? t('access.acceptEdits')
    : t('access.workspaceWrite');
}

export function localizedSeatStatus(status: string): string {
  const s = (status || '').toLowerCase();
  if (s === 'queued') return t('msg.statusQueued');
  if (s === 'running') return t('msg.statusRunning');
  if (s === 'streaming') return t('msg.statusStreaming');
  if (s === 'cancelled') return t('msg.statusCancelled');
  if (s === 'interrupted') return t('msg.statusInterrupted');
  if (s === 'error') return t('msg.statusError');
  return status;
}
