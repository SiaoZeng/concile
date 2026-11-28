/**
 * Concile UI Internationalization (i18n) — English (`en`), Traditional Chinese / Taiwan (`zh-TW`), and German (`de`).
 *
 * - Default locale: `en`.
 * - Auto-detection order on boot: URL `?lang=` -> persisted DB locale -> `localStorage` -> host context locale -> `navigator.languages` -> `en`.
 * - Strict TypeScript key parity: `ZH_TW` and `DE` must satisfy `Record<MessageKey, string>`.
 */

export type Locale = 'en' | 'zh-TW' | 'de';

export const SUPPORTED_LOCALES: readonly Locale[] = ['en', 'zh-TW', 'de'] as const;

export const LOCALE_OPTIONS: ReadonlyArray<{ id: Locale; shortLabel: string; label: string }> = [
  { id: 'en', shortLabel: 'EN', label: 'English' },
  { id: 'zh-TW', shortLabel: '繁中', label: '繁體中文（台灣）' },
  { id: 'de', shortLabel: 'DE', label: 'Deutsch' },
];

export interface LocalizedSlashCommand {
  name: string;
  usage: string;
  description: string;
  badges: string[];
  insert: string;
}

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

const EN = {
  // Sidebar & Shell
  'sidebar.projects': 'Projects',
  'sidebar.newChatTitle': 'New Concile chat',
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
  'provider.hermesProfileDefault': 'Profile default ({profile})',
  'provider.addModel': '+ Add another model',
  'provider.reloadCatalog': '↻ Reload models & projects',
  'provider.name.antigravity': 'Antigravity (Gemini / Claude)',
  'provider.name.codex': 'ChatGPT / Codex',
  'provider.name.claude': 'Claude Code',
  'provider.name.hermes': 'Hermes Agent',
  'provider.name.opencode': 'OpenCode (ACP)',
  'provider.name.pi': 'Pi Coding Agent (RPC)',
  'provider.name.acp': 'ACP Agent',

  // Access mode labels
  'access.plan': 'Plan',
  'access.planReadOnly': 'Plan (Read-Only)',
  'access.readOnly': 'Read-Only',
  'access.safeReadOnly': 'Read-Only (Unavailable)',
  'access.acceptEdits': 'Accept Edits',
  'access.workspaceWrite': 'Workspace Write',
  'access.workspaceEdit': 'Workspace Edit (Unavailable)',
  'access.turboMode': 'Turbo Mode',
  'access.fullAccess': 'Full Access',
  'access.fullAccessYolo': 'Full Access (Yolo)',
  'access.unavailable': 'Unavailable',
  'policy.blockedHint': 'Blocked: {reason}',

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
  'menu.forkStream': 'Fork → Chat',
  'menu.forkSplit': 'Fork → Split',
  'menu.stop': 'Stop',
  'menu.archive': 'Archive',
  'menu.unarchive': 'Unarchive',
  'menu.delete': 'Delete',

  // Toasts
  'toast.nothingToCopy': 'Nothing to copy',
  'toast.copied': '{label} copied',
  'toast.clipboardBlocked': 'Clipboard access blocked',
  'toast.chatForked': 'Chat forked',
  'toast.splitForked': 'Split view forked',
  'toast.unarchived': 'Restored from archive',
  'toast.archived': 'Archived',
  'toast.deleted': 'Chat deleted',
  'toast.stopped': 'Run stopped',

  // Banners
  'banner.notice': 'Notice:',

  // Composer & Mention Bar
  'composer.placeholder':
    'Message all — /goal, /plan, /review … or @neon / @codex / @claude / @hermes … (Enter = Send)',
  'composer.commandsChip': '/ Commands',
  'composer.commandsTitle': 'Slash commands (/goal, /plan, /grill-me, /compact, /review, /boost …)',
  'composer.allChip': '@all',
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
  'composer.slashGoalClear': '⚡ /goal clear (Codex thread/goal/clear) · ',
  'composer.slashGoal': '⚡ /goal (AGY native + Codex thread/goal/set · up to 8h) · ',
  'composer.slashCompact': '⚡ /compact (AGY native + Codex thread/compact/start) · ',
  'composer.slashReview': '⚡ /review (Codex review/start + all) · ',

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
  'msg.steerBtn': 'Steer',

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
  'interaction.inputPlaceholder': 'Type your response…',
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
  'worktree.canApplyYes': 'applies cleanly',
  'worktree.canApplyNo': 'conflict / blocked',
  'worktree.noChanges': '(no changes)',
  'worktree.testPassed': 'Tests passed',
  'worktree.testFailed': 'Tests failed',
  'worktree.testUnknown': 'No tests observed for this patch',
  'worktree.confirmApply': 'Apply this patch',
  'worktree.closePreview': 'Close',
  'workflow.label': 'Workflow',
  'workflow.resume': 'Resume',
  'workflow.verify': 'Verify',
  'workflow.handoverEvidence': 'Diff {diff} · Tests {tests}',
  'workflow.stepProgress': 'step {current}/{total}',
  'workflow.verdict': 'Verifier: {verdict}',
} as const;

export type MessageKey = keyof typeof EN;

const ZH_TW: Record<MessageKey, string> = {
  // Sidebar & Shell
  'sidebar.projects': '專案',
  'sidebar.newChatTitle': '新增 Concile 對話',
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
  'provider.hermesProfileDefault': '設定檔預設（{profile}）',
  'provider.addModel': '+ 新增其他模型',
  'provider.reloadCatalog': '↻ 重新載入模型與專案',
  'provider.name.antigravity': 'Antigravity（Gemini / Claude）',
  'provider.name.codex': 'ChatGPT / Codex',
  'provider.name.claude': 'Claude Code',
  'provider.name.hermes': 'Hermes Agent',
  'provider.name.opencode': 'OpenCode（ACP）',
  'provider.name.pi': 'Pi Coding Agent（RPC）',
  'provider.name.acp': 'ACP 代理',

  // Access mode labels
  'access.plan': '規劃',
  'access.planReadOnly': '規劃（唯讀）',
  'access.readOnly': '唯讀',
  'access.safeReadOnly': '唯讀（不支援）',
  'access.acceptEdits': '允許編輯',
  'access.workspaceWrite': '工作區寫入',
  'access.workspaceEdit': '工作區編輯（不支援）',
  'access.turboMode': 'Turbo 全權模式',
  'access.fullAccess': '完整權限',
  'access.fullAccessYolo': '完整權限（Yolo）',
  'access.unavailable': '無法使用',
  'policy.blockedHint': '已封鎖：{reason}',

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
  'menu.forkStream': '分支 → 串流檢視',
  'menu.forkSplit': '分支 → 並排檢視',
  'menu.stop': '停止',
  'menu.archive': '封存',
  'menu.unarchive': '取消封存',
  'menu.delete': '刪除',

  // Toasts
  'toast.nothingToCopy': '沒有可複製的內容',
  'toast.copied': '已複製{label}',
  'toast.clipboardBlocked': '剪貼簿存取受阻',
  'toast.chatForked': '已建立對話分支',
  'toast.splitForked': '已建立並排分支',
  'toast.unarchived': '已取消封存',
  'toast.archived': '已封存',
  'toast.deleted': '已刪除對話',
  'toast.stopped': '已停止執行',

  // Banners
  'banner.notice': '提示：',

  // Composer & Mention Bar
  'composer.placeholder':
    '傳送給所有人 — /goal、/plan、/review … 或 @neon / @codex / @claude / @hermes …（Enter 傳送）',
  'composer.commandsChip': '/ 指令',
  'composer.commandsTitle': '斜線指令（/goal、/plan、/grill-me、/compact、/review、/boost …）',
  'composer.allChip': '@全部',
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
  'composer.slashGoalClear': '⚡ /goal clear（Codex thread/goal/clear）· ',
  'composer.slashGoal': '⚡ /goal（AGY 原生 + Codex thread/goal/set · 最長 8 小時）· ',
  'composer.slashCompact': '⚡ /compact（AGY 原生 + Codex thread/compact/start）· ',
  'composer.slashReview': '⚡ /review（Codex review/start + 全部）· ',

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
  'msg.steerBtn': '引導',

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
  'interaction.inputPlaceholder': '請輸入回覆…',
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
  'worktree.canApplyYes': '可安全套用',
  'worktree.canApplyNo': '衝突 / 受阻',
  'worktree.noChanges': '（無變更）',
  'worktree.testPassed': '測試通過',
  'worktree.testFailed': '測試失敗',
  'worktree.testUnknown': '此修補程式尚無測試結果',
  'worktree.confirmApply': '套用此修補程式',
  'worktree.closePreview': '關閉',
  'workflow.label': '工作流',
  'workflow.resume': '繼續',
  'workflow.verify': '驗證',
  'workflow.handoverEvidence': '差異 {diff} · 測試 {tests}',
  'workflow.stepProgress': '步驟 {current}/{total}',
  'workflow.verdict': '驗證：{verdict}',
};

const DE: Record<MessageKey, string> = {
  // Sidebar & Shell
  'sidebar.projects': 'Projekte',
  'sidebar.newChatTitle': 'Neuer Concile-Chat',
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
  'provider.hermesProfileDefault': 'Profil-Default ({profile})',
  'provider.addModel': '+ Weiteres Modell hinzufügen',
  'provider.reloadCatalog': '↻ Modelle & Projekte laden',
  'provider.name.antigravity': 'Antigravity (Gemini / Claude)',
  'provider.name.codex': 'ChatGPT / Codex',
  'provider.name.claude': 'Claude Code',
  'provider.name.hermes': 'Hermes Agent',
  'provider.name.opencode': 'OpenCode (ACP)',
  'provider.name.pi': 'Pi Coding Agent (RPC)',
  'provider.name.acp': 'ACP-Agent',

  // Access mode labels
  'access.plan': 'Plan',
  'access.planReadOnly': 'Plan (Read-Only)',
  'access.readOnly': 'Read-Only',
  'access.safeReadOnly': 'Read-Only (nicht verfügbar)',
  'access.acceptEdits': 'Accept Edits',
  'access.workspaceWrite': 'Workspace Write',
  'access.workspaceEdit': 'Workspace Edit (nicht verfügbar)',
  'access.turboMode': 'Turbo Mode',
  'access.fullAccess': 'Full Access',
  'access.fullAccessYolo': 'Full Access (Yolo)',
  'access.unavailable': 'Nicht verfügbar',
  'policy.blockedHint': 'Blockiert: {reason}',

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
  'menu.forkStream': 'Abzweigen → Chat (Fork)',
  'menu.forkSplit': 'Abzweigen → Spalten (Fork)',
  'menu.stop': 'Stopp',
  'menu.archive': 'Archivieren',
  'menu.unarchive': 'Dearchivieren',
  'menu.delete': 'Löschen',

  // Toasts
  'toast.nothingToCopy': 'Nichts zum Kopieren vorhanden',
  'toast.copied': '{label} kopiert',
  'toast.clipboardBlocked': 'Zwischenablage blockiert',
  'toast.chatForked': 'Concile-Chat abgezweigt',
  'toast.splitForked': 'Concile-Split abgezweigt',
  'toast.unarchived': 'Aus Archiv geholt',
  'toast.archived': 'Archiviert',
  'toast.deleted': 'Chat gelöscht',
  'toast.stopped': 'Lauf gestoppt',

  // Banners
  'banner.notice': 'Hinweis:',

  // Composer & Mention Bar
  'composer.placeholder':
    'Nachricht an alle – /goal, /plan, /review … oder @neon / @codex / @claude / @hermes … (Enter = Senden)',
  'composer.commandsChip': '/ Befehle',
  'composer.commandsTitle': 'Slash-Befehle (/goal, /plan, /grill-me, /compact, /review, /boost …)',
  'composer.allChip': '@alle',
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
  'composer.slashGoalClear': '⚡ /goal clear (Codex thread/goal/clear) · ',
  'composer.slashGoal': '⚡ /goal (AGY nativ + Codex thread/goal/set · bis 8 h) · ',
  'composer.slashCompact': '⚡ /compact (AGY nativ + Codex thread/compact/start) · ',
  'composer.slashReview': '⚡ /review (Codex review/start + alle) · ',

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
  'msg.steerBtn': 'Steer',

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
  'interaction.inputPlaceholder': 'Antwort eingeben…',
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
  'worktree.canApplyYes': 'sauber anwendbar',
  'worktree.canApplyNo': 'Konflikt / blockiert',
  'worktree.noChanges': '(keine Änderungen)',
  'worktree.testPassed': 'Tests bestanden',
  'worktree.testFailed': 'Tests fehlgeschlagen',
  'worktree.testUnknown': 'Kein Testnachweis für diesen Patch',
  'worktree.confirmApply': 'Diesen Patch übernehmen',
  'worktree.closePreview': 'Schließen',
  'workflow.label': 'Workflow',
  'workflow.resume': 'Fortsetzen',
  'workflow.verify': 'Prüfen',
  'workflow.handoverEvidence': 'Diff {diff} · Tests {tests}',
  'workflow.stepProgress': 'Schritt {current}/{total}',
  'workflow.verdict': 'Prüfer: {verdict}',
};

const CATALOGS: Record<Locale, Record<MessageKey, string>> = {
  en: EN,
  'zh-TW': ZH_TW,
  de: DE,
};

const SLASH_COMMANDS_BY_LOCALE: Record<Locale, LocalizedSlashCommand[]> = {
  en: [
    {
      name: 'goal',
      usage: '/goal <objective>',
      description: 'Autonomous long-running mode until verified completion (AGY native + Codex thread/goal/set · up to 8h).',
      badges: ['AGY native', 'Codex native', 'All'],
      insert: '/goal ',
    },
    {
      name: 'goal clear',
      usage: '/goal clear',
      description: 'End/clear an active thread goal in Codex (thread/goal/clear).',
      badges: ['Codex native'],
      insert: '/goal clear',
    },
    {
      name: 'plan',
      usage: '/plan <task>',
      description: 'Analyze the codebase and produce a verifiable implementation plan.',
      badges: ['AGY native', 'All'],
      insert: '/plan ',
    },
    {
      name: 'grill-me',
      usage: '/grill-me [topic]',
      description: 'Resolve design decisions via interview (one focused question at a time with recommendations).',
      badges: ['AGY native', 'All'],
      insert: '/grill-me ',
    },
    {
      name: 'compact',
      usage: '/compact [focus]',
      description: 'Summarize context and free memory (AGY native + Codex thread/compact/start).',
      badges: ['AGY native', 'Codex native'],
      insert: '/compact',
    },
    {
      name: 'review',
      usage: '/review [focus]',
      description: 'Independent code and diff review (Codex native review/start + all providers).',
      badges: ['Codex native', 'All'],
      insert: '/review ',
    },
    {
      name: 'boost',
      usage: '/boost <task>',
      description: 'Deep multi-perspective reasoning, strategy, and rigorous verification.',
      badges: ['AGY native', 'All'],
      insert: '/boost ',
    },
    {
      name: 'teamwork',
      usage: '/teamwork <task>',
      description: 'Coordinated multi-agent execution for larger work packages.',
      badges: ['AGY native', 'All'],
      insert: '/teamwork ',
    },
    {
      name: 'swarm',
      usage: '/swarm <task>',
      description: 'Parallel agent swarm with named workers and verifier.',
      badges: ['AGY native', 'All'],
      insert: '/swarm ',
    },
    {
      name: 'learn',
      usage: '/learn [insight]',
      description: 'Persist corrections or proven patterns permanently as a skill or rule.',
      badges: ['AGY native', 'All'],
      insert: '/learn ',
    },
    {
      name: 'discuss',
      usage: '/discuss [prompt]',
      description: 'Discussion round: all active participants respond directly to each other.',
      badges: ['Concile'],
      insert: '/discuss ',
    },
    {
      name: 'stop',
      usage: '/stop [@seat]',
      description: 'Immediately stop a targeted seat or all running and queued agents in this room.',
      badges: ['Concile'],
      insert: '/stop',
    },
  ],
  'zh-TW': [
    {
      name: 'goal',
      usage: '/goal <目標>',
      description: '自主長時執行模式，直到驗證完成（AGY 原生 + Codex thread/goal/set · 最長 8 小時活動監控）。',
      badges: ['AGY 原生', 'Codex 原生', '全部'],
      insert: '/goal ',
    },
    {
      name: 'goal clear',
      usage: '/goal clear',
      description: '結束並清除 Codex 目前的執行目標（thread/goal/clear）。',
      badges: ['Codex 原生'],
      insert: '/goal clear',
    },
    {
      name: 'plan',
      usage: '/plan <任務>',
      description: '分析程式碼庫、釐清需求並產出可驗證的實作計畫。',
      badges: ['AGY 原生', '全部'],
      insert: '/plan ',
    },
    {
      name: 'grill-me',
      usage: '/grill-me [主題]',
      description: '透過互動訪談釐清設計決策（每次提出一個聚焦問題並附建議選項）。',
      badges: ['AGY 原生', '全部'],
      insert: '/grill-me ',
    },
    {
      name: 'compact',
      usage: '/compact [焦點]',
      description: '壓縮摘要上下文並釋放記憶空間（AGY 原生 + Codex thread/compact/start）。',
      badges: ['AGY 原生', 'Codex 原生'],
      insert: '/compact',
    },
    {
      name: 'review',
      usage: '/review [焦點]',
      description: '獨立的程式碼與變更審查（Codex 原生 review/start + 所有供應商）。',
      badges: ['Codex 原生', '全部'],
      insert: '/review ',
    },
    {
      name: 'boost',
      usage: '/boost <任務>',
      description: '深度多角度推理、策略規劃與嚴格驗證。',
      badges: ['AGY 原生', '全部'],
      insert: '/boost ',
    },
    {
      name: 'teamwork',
      usage: '/teamwork <任務>',
      description: '多代理協同分工處理較大的任務項目。',
      badges: ['AGY 原生', '全部'],
      insert: '/teamwork ',
    },
    {
      name: 'swarm',
      usage: '/swarm <任務>',
      description: '平行代理蜂群模式，具名分工並交叉驗證。',
      badges: ['AGY 原生', '全部'],
      insert: '/swarm ',
    },
    {
      name: 'learn',
      usage: '/learn [心得]',
      description: '將修正經驗或最佳實務永久整理成 Skill 或規則。',
      badges: ['AGY 原生', '全部'],
      insert: '/learn ',
    },
    {
      name: 'discuss',
      usage: '/discuss [引導]',
      description: '互相討論回合：所有啟用中的成員直接針對彼此的回覆進行回應。',
      badges: ['Concile'],
      insert: '/discuss ',
    },
    {
      name: 'stop',
      usage: '/stop [@seat]',
      description: '立即停止指定成員或此房間內所有執行中與排隊中的代理。',
      badges: ['Concile'],
      insert: '/stop',
    },
  ],
  de: [
    {
      name: 'goal',
      usage: '/goal <Ziel>',
      description: 'Autonomer Langläufer bis zur verifizierten Fertigstellung (AGY nativ + Codex thread/goal/set · bis 8 h).',
      badges: ['AGY nativ', 'Codex nativ', 'Alle'],
      insert: '/goal ',
    },
    {
      name: 'goal clear',
      usage: '/goal clear',
      description: 'Beendet/löscht ein aktives Thread-Ziel bei Codex (thread/goal/clear).',
      badges: ['Codex nativ'],
      insert: '/goal clear',
    },
    {
      name: 'plan',
      usage: '/plan <Aufgabe>',
      description: 'Codebase analysieren und einen prüfbaren Implementierungsplan erstellen.',
      badges: ['AGY nativ', 'Alle'],
      insert: '/plan ',
    },
    {
      name: 'grill-me',
      usage: '/grill-me [Thema]',
      description: 'Design-Entscheidungen im Interview klären (eine Frage nach der anderen).',
      badges: ['AGY nativ', 'Alle'],
      insert: '/grill-me ',
    },
    {
      name: 'compact',
      usage: '/compact [Fokus]',
      description: 'Kontext zusammenfassen und Speicher freigeben (AGY nativ + Codex thread/compact/start).',
      badges: ['AGY nativ', 'Codex nativ'],
      insert: '/compact',
    },
    {
      name: 'review',
      usage: '/review [Fokus]',
      description: 'Unabhängiges Code- und Änderungs-Review (Codex nativ review/start + alle Provider).',
      badges: ['Codex nativ', 'Alle'],
      insert: '/review ',
    },
    {
      name: 'boost',
      usage: '/boost <Aufgabe>',
      description: 'Tiefes Multi-Perspektiven-Reasoning und strenge Verifikation.',
      badges: ['AGY nativ', 'Alle'],
      insert: '/boost ',
    },
    {
      name: 'teamwork',
      usage: '/teamwork <Aufgabe>',
      description: 'Koordinierte Multi-Agenten-Bearbeitung für größere Arbeitspakete.',
      badges: ['AGY nativ', 'Alle'],
      insert: '/teamwork ',
    },
    {
      name: 'swarm',
      usage: '/swarm <Aufgabe>',
      description: 'Paralleler Agenten-Swarm mit benannten Workern und Verifier.',
      badges: ['AGY nativ', 'Alle'],
      insert: '/swarm ',
    },
    {
      name: 'learn',
      usage: '/learn [Erkenntnis]',
      description: 'Korrekturen oder bewährte Muster dauerhaft als Skill oder Regel festhalten.',
      badges: ['AGY nativ', 'Alle'],
      insert: '/learn ',
    },
    {
      name: 'discuss',
      usage: '/discuss [Impuls]',
      description: 'Diskussionsrunde: Alle aktiven Teilnehmer reagieren aufeinander.',
      badges: ['Concile'],
      insert: '/discuss ',
    },
    {
      name: 'stop',
      usage: '/stop [@seat]',
      description: 'Stoppt sofort einen gezielten Seat oder alle laufenden und eingereihten Agenten in diesem Raum.',
      badges: ['Concile'],
      insert: '/stop',
    },
  ],
};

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
  const table = CATALOGS[activeLocale] || EN;
  let template = table[key] ?? EN[key] ?? key;
  if (vars) {
    for (const [k, v] of Object.entries(vars)) {
      template = template.replaceAll(`{${k}}`, String(v));
    }
  }
  return template;
}

export function getLocalizedSlashCommands(locale: Locale = activeLocale): LocalizedSlashCommand[] {
  return SLASH_COMMANDS_BY_LOCALE[locale] || SLASH_COMMANDS_BY_LOCALE.en;
}

export function localizedProviderLabel(provider: string, fallback?: string): string {
  if (provider === 'antigravity') return t('provider.name.antigravity');
  if (provider === 'codex') return t('provider.name.codex');
  if (provider === 'claude') return t('provider.name.claude');
  if (provider === 'hermes_acp') return 'Hermes (ACP)';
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
