"""Typed `concile_app_dispatch` requests and the turn engine's `SendRequest` (plan task 4E, assessment P2-5).

One frozen dataclass per app action (`REQUEST_TYPES`), parsed once at the dispatch boundary by
`parse_request(action, payload)`; the handlers in `concile/server_dispatch.py` receive typed requests only. The
MCP input schema of `concile_app_dispatch` (`dispatch_input_schema`, used by `concile/mcp_protocol.py`) is
derived from these dataclasses, so the advertised schema and the server's validator share one source.

Validation rules (stdlib only, no coercion):

* **Types** come from the annotations: `str`, `int` (a JSON integer; `true`/`false` are not integers),
  `float` (any JSON number), `bool`, `List[T]`, `Dict[str, Any]` (a JSON object), `Optional[T]`, `Union[...]`,
  `Any` and nested request objects (`payload`). A value of another JSON type is refused with
  `dispatch.app.field_type`, which names the field and the expected type, never the value.
* **`null` is absent:** the UI sends `null` for unset optional fields (`run_id: refs.runId`,
  `expected_goal_revision: sc.goal_revision`), and today's handlers treated `null` like a missing key, so a
  `null` value takes the field's default.
* **Required fields** carry the message key of their legacy check in their metadata (`prompt` ->
  `dispatch.app.prompt`); absent, `null`, blank strings and empty lists count as missing.
* **Unknown fields are ignored and logged** (names only, at debug level). This preserves today's behavior: the
  advertised schema always said `additionalProperties: false`, but the server never enforced it and silently
  ignored extra keys (e.g. a `prompt` sent along with `create_room`). `strict=True` refuses them with
  `dispatch.app.field_unknown`; the compatibility corpus uses it to pin that the UI sends no unknown field.
* **Enumerations and ranges** (`layout`, `access_mode`, `auto_max_rounds`, ...) are advertised in the schema but
  normalized by the domain layer as before (fallback or clamp, e.g. `EventLog.ensure_room`), except where an
  action check refused them already (`set_access_all`, `set_locale`, subactions).
* Messages never echo a value that could be a secret: field names are redacted and truncated, and the few
  messages that quote an operation or locale name quote it redacted and truncated.
"""

from __future__ import annotations

import dataclasses
import typing
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Type, TypeVar, Union

from concile.db_schema import MAX_AUTO_MAX_ROUNDS, MIN_AUTO_MAX_ROUNDS, VALID_ACCESS_MODES
from concile.i18n import normalize_locale, t
from concile.log import get_logger
from concile.providers.drivers import DRIVER_SPECS, ROOM_STEER_DISPATCH_ACTION, is_valid_instance_id
from concile.providers.instances import validate_instance
from concile.redaction import VALID_EVENT_KINDS, redact_text
from concile.room_io import MAX_CHUNK_BYTES, MAX_DOCUMENT_BYTES, MIN_CHUNK_BYTES
from concile.search import DEFAULT_LIMIT, MAX_LIMIT, MAX_OFFSET, SearchQueryError, parse_query

logger = get_logger(__name__)

MAX_WORKFLOW_WAIT_SECONDS = 1810
WORKFLOW_WAIT_SUBACTIONS = frozenset({"start", "resume", "verify"})
INSTANCE_SUBACTIONS = ("list", "save", "delete", "enable")
WORKTREE_SUBACTIONS = ("list", "plan", "create", "inspect", "preview_patch", "apply_patch", "prune", "set_enabled")
WORKFLOW_SUBACTIONS = ("list", "start", "create", "resume", "verify", "get", "pause", "cancel", "export",
                       "create_handover", "set_enabled")
SCHEDULE_SUBACTIONS = ("list", "create", "pause", "resume", "delete", "set_enabled")


class DispatchInputError(ValueError):
    """A `concile_app_dispatch` payload the validator refused (journaled as `failed`, before any write)."""


def _quoted(value: Any) -> str:
    """`repr` of a client-supplied name for an error message: redacted and truncated, never a secret."""
    return repr(redact_text(str(value))[:40])


# ---------------------------------------------------------------------- field metadata (one schema source)

def _meta(*, required: str = "", **schema: Any) -> Dict[str, Any]:
    """Field metadata: `required` names the message key of a missing value, `schema` extends the derived schema."""
    out: Dict[str, Any] = {}
    if required:
        out["required"] = required
    if schema:
        out["schema"] = schema
    return out


# Shared schema facets: a field that several actions declare must advertise one schema (`dispatch_input_schema`).
_LAYOUT = {"enum": ["stream", "split"]}
_ACCESS_MODE = {"enum": ["read-only", "workspace-edit", "full-access", "turbo"]}
_MCP_PROFILE = {"enum": ["lean", "full"]}
_AUTO_MODE = {"enum": ["off", "group", "consensus", "complete"]}
_AUTO_MAX_ROUNDS = {"minimum": MIN_AUTO_MAX_ROUNDS, "maximum": MAX_AUTO_MAX_ROUNDS,
                    "description": "Round limit for group chat or Autopilot. Zero removes the round limit."}
_COPY_MODE = {"enum": ["markdown", "last_round", "room_id", "workspace"]}
_ENV_ITEMS = {
    "maxItems": 64,
    "description": "Env overlay; secret-like names, and literal values that look like a secret, must use "
                   "`ref` (env:NAME or keychain:SERVICE:ACCOUNT).",
    "items": {
        "type": "object",
        "properties": {"name": {"type": "string"}, "value": {"type": "string"}, "ref": {"type": "string"}},
        "required": ["name"],
        "additionalProperties": False,
    },
}


# ---------------------------------------------------------------------- requests


@dataclass(frozen=True)
class DispatchRequest:
    """Fields every action accepts: the action name, the room scope and the request journal's identity.

    `room_id` and `client_request_id` are also read (and validated as identifiers) by the server before parsing,
    because a refused payload is journaled under them.
    """

    action: str = ""
    room_id: str = ""
    client_request_id: str = ""

    def check(self) -> None:
        """Action-specific checks beyond the field types (pure; run by `parse_request` before any write)."""


@dataclass(frozen=True)
class SendChatRequest(DispatchRequest):
    """`send`: a chat message (slash commands and `@mentions` are parsed by the turn engine)."""

    prompt: str = field(default="", metadata=_meta(required="dispatch.app.prompt"))
    expected_auto_mode: Optional[str] = field(default=None, metadata=_meta(**_AUTO_MODE))
    expected_auto_max_rounds: Optional[int] = field(default=None, metadata=_meta(**_AUTO_MAX_ROUNDS))
    targets: Optional[List[str]] = None
    attachment_ids: Optional[List[str]] = None


@dataclass(frozen=True)
class DiscussRequest(DispatchRequest):
    """`discuss`: start a discussion round (the prompt may be empty)."""

    prompt: str = ""


@dataclass(frozen=True)
class RequestStatusRequest(DispatchRequest):
    """`request_status`: the journaled outcome of `client_request_id` (never journaled itself)."""


@dataclass(frozen=True)
class CreateRoomRequest(DispatchRequest):
    """`create_room`: the explicit create path (the room's defaults apply to absent fields)."""

    title: str = ""
    workspace: str = ""
    seat_configs: Optional[List[Dict[str, Any]]] = None
    layout: str = field(default="stream", metadata=_meta(**_LAYOUT))
    access_mode: str = field(default="full-access", metadata=_meta(**_ACCESS_MODE))
    serial_writers: bool = False
    mcp_profile: str = field(default="lean", metadata=_meta(**_MCP_PROFILE))
    auto_mode: str = field(default="group", metadata=_meta(**_AUTO_MODE))
    auto_max_rounds: Optional[int] = field(default=None, metadata=_meta(**_AUTO_MAX_ROUNDS))
    auto_compact: bool = True


@dataclass(frozen=True)
class DeleteRoomRequest(DispatchRequest):
    """`delete_room`: delete `room_id` over its deletion barrier."""

    def check(self) -> None:
        if not self.room_id.strip():
            raise DispatchInputError(t("dispatch.app.id_invalid", field="room_id"))


@dataclass(frozen=True)
class UpdateRoomRequest(DispatchRequest):
    """`update_room`: `None` (absent or `null`) leaves a setting unchanged."""

    title: Optional[str] = None
    workspace: Optional[str] = None
    layout: Optional[str] = field(default=None, metadata=_meta(**_LAYOUT))
    access_mode: Optional[str] = field(default=None, metadata=_meta(**_ACCESS_MODE))
    serial_writers: Optional[bool] = None
    mcp_profile: Optional[str] = field(default=None, metadata=_meta(**_MCP_PROFILE))
    auto_mode: Optional[str] = field(default=None, metadata=_meta(**_AUTO_MODE))
    auto_max_rounds: Optional[int] = field(default=None, metadata=_meta(**_AUTO_MAX_ROUNDS))
    auto_compact: Optional[bool] = None


@dataclass(frozen=True)
class SetRoomFlagsRequest(DispatchRequest):
    """`set_room_flags`: `None` leaves a flag unchanged."""

    pinned: Optional[bool] = None
    unread: Optional[bool] = None
    archived: Optional[bool] = None


@dataclass(frozen=True)
class ForkRoomRequest(DispatchRequest):
    """`fork_room`: copy the room (title and layout default to the source's)."""

    title: Optional[str] = None
    layout: Optional[str] = field(default=None, metadata=_meta(**_LAYOUT))


@dataclass(frozen=True)
class CopyRoomRequest(DispatchRequest):
    """`copy_room`: text to copy (an unknown mode copies the transcript as Markdown)."""

    copy_mode: str = field(default="markdown", metadata=_meta(**_COPY_MODE))

    @property
    def mode(self) -> str:
        return self.copy_mode.strip().lower() or "markdown"


@dataclass(frozen=True)
class UpdateSeatsRequest(DispatchRequest):
    """`update_seats`: replace the room's seat configurations."""

    seat_configs: List[Dict[str, Any]] = field(default_factory=list,
                                               metadata=_meta(required="dispatch.app.seats_input"))


@dataclass(frozen=True)
class ConfirmGoalRequest(DispatchRequest):
    goal_id: str = ""
    expected_goal_revision: int = -1

    def check(self) -> None:
        if not self.goal_id or self.expected_goal_revision < 0:
            raise DispatchInputError(t("goal.resume_stale"))


@dataclass(frozen=True)
class WorkCreateRequest(DispatchRequest):
    work_kind: str = field(default="", metadata=_meta(enum=["job", "request", "decision"]))
    work_summary: str = ""
    work_target: str = ""
    work_reference: str = ""
    work_due_at: Optional[float] = None
    work_depends_on: str = ""
    work_resource: str = ""

    def check(self) -> None:
        if self.work_kind not in ("job", "request", "decision") or not self.work_summary.strip() or not self.work_target:
            raise DispatchInputError(t("ledger.work.invalid"))


@dataclass(frozen=True)
class WorkCheckRequest(DispatchRequest):
    work_item_id: str = ""
    work_revision: int = 0

    def check(self) -> None:
        if not self.work_item_id or self.work_revision < 1:
            raise DispatchInputError(t("ledger.work.invalid"))


@dataclass(frozen=True)
class WorkScheduleRequest(WorkCheckRequest):
    work_check_now: bool = False


@dataclass(frozen=True)
class WorkTeamRequest(DispatchRequest):
    work_team_digest: str = ""

    def check(self) -> None:
        digest = self.work_team_digest
        if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise DispatchInputError(t("work.team_denied"))


@dataclass(frozen=True)
class WorkReviewRequest(DispatchRequest):
    work_review_digest: str = ""

    def check(self) -> None:
        digest = self.work_review_digest
        if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise DispatchInputError(t("work.review_denied"))


@dataclass(frozen=True)
class WorkUpdateRequest(WorkCheckRequest):
    work_state: str = ""
    work_detail: str = ""
    work_resume_digest: str = ""

    def check(self) -> None:
        super().check()
        token = self.work_resume_digest
        if token and (self.work_state != "completed" or len(token) != 64 or any(c not in "0123456789abcdef" for c in token)):
            raise DispatchInputError(t("work.resume_denied"))
        if not self.work_state or self.work_state == "forwarded":
            raise DispatchInputError(t("ledger.work.invalid"))


@dataclass(frozen=True)
class WorkLinkRequest(WorkCheckRequest):
    work_duplicate_of: str = ""
    work_other_revision: int = 0

    def check(self) -> None:
        super().check()
        if not self.work_duplicate_of or self.work_duplicate_of == self.work_item_id or self.work_other_revision < 1:
            raise DispatchInputError(t("ledger.work.invalid"))


@dataclass(frozen=True)
class WorkForwardRequest(DispatchRequest):
    work_draft_id: str = ""

    def check(self) -> None:
        if not self.work_draft_id:
            raise DispatchInputError(t("ledger.work.invalid"))


@dataclass(frozen=True)
class RequestContextGapRequest(DispatchRequest):
    seat_handle: str = ""
    seq: int = 0
    revision: str = ""

    def check(self) -> None:
        if not self.seat_handle or self.seq < 1 or not self.revision:
            raise DispatchInputError(t("context.gap_changed"))


@dataclass(frozen=True)
class SetAccessAllRequest(DispatchRequest):
    """`set_access_all`: one access mode for every seat (`full-access`/`turbo` map to each driver's full mode)."""

    access_mode: str = field(default="", metadata=_meta(**_ACCESS_MODE))

    @property
    def mode(self) -> str:
        return self.access_mode.strip().lower()

    def check(self) -> None:
        if self.mode not in VALID_ACCESS_MODES:
            raise DispatchInputError(t("dispatch.app.access_invalid", mode=_quoted(self.access_mode)))


@dataclass(frozen=True)
class RecordDecisionRequest(DispatchRequest):
    """`record_decision`: append a user decision event."""

    prompt: str = field(default="", metadata=_meta(required="dispatch.app.prompt"))


@dataclass(frozen=True)
class SteerRequest(DispatchRequest):
    """`steer_seat` (and its legacy alias): native mid-turn steering or queued guidance for a seat."""

    prompt: str = ""
    seat_handle: str = ""
    run_id: str = ""
    expected_turn_id: str = ""


@dataclass(frozen=True)
class StopRunRequest(DispatchRequest):
    """`stop_run`: stop the room, one run, or some seats (`targets` wins over `seat_handle`)."""

    targets: Optional[List[str]] = None
    seat_handle: Optional[str] = None
    run_id: Optional[str] = None

    @property
    def seat_handles(self) -> Optional[List[str]]:
        """The seats to stop, or None for every seat of the run or room."""
        if self.targets:
            return [x.strip() for x in self.targets if x.strip()]
        handle = (self.seat_handle or "").strip()
        return [handle] if handle else None

    def check(self) -> None:
        if self.targets and not self.seat_handles:
            raise DispatchInputError(t("dispatch.app.id_invalid", field="targets"))


@dataclass(frozen=True)
class ResetSessionsRequest(DispatchRequest):
    """`reset_sessions`: forget every seat's provider session."""


@dataclass(frozen=True)
class SetLocaleRequest(DispatchRequest):
    """`set_locale`: persist the UI locale (`room_id` names the snapshot to return)."""

    locale: str = ""

    def check(self) -> None:
        if not normalize_locale(self.locale.strip()):
            raise DispatchInputError(t("dispatch.app.locale_invalid", value=_quoted(self.locale)))


@dataclass(frozen=True)
class ResolveInteractionRequest(DispatchRequest):
    """`resolve_interaction`: answer an approval, user-input, rewind, handover or goal-recovery interaction."""

    interaction_id: str = field(default="", metadata=_meta(required="dispatch.app.interaction_input"))
    decision: str = field(default="", metadata=_meta(required="dispatch.app.interaction_input"))
    resume_now: bool = False
    answers: Optional[Dict[str, Any]] = None
    text: Optional[str] = None
    seat_handle: Optional[str] = None
    expected_goal_revision: Optional[int] = None
    expected_attempt_id: Optional[str] = None
    expected_workspace_anchor_hash: Optional[str] = None
    expected_policy_hash: Optional[str] = None
    expected_provider_request_id: Optional[str] = None


@dataclass(frozen=True)
class ReconcileGoalsRequest(DispatchRequest):
    """`reconcile_goals`: reconcile the room's durable goals with their providers."""


@dataclass(frozen=True)
class UploadAttachmentRequest(DispatchRequest):
    """`upload_attachment`: from `file_path`, else `base64_data`, else `text`."""

    filename: str = ""
    mime_type: str = ""
    seat_handle: str = ""
    file_path: Optional[str] = None
    base64_data: Optional[str] = None
    text: Optional[str] = None

    def check(self) -> None:
        if not self.file_path and self.base64_data is None and self.text is None:
            raise DispatchInputError(t("dispatch.app.attachment_input"))


@dataclass(frozen=True)
class DeleteAttachmentRequest(DispatchRequest):
    """`delete_attachment`: remove one attachment of the room."""

    attachment_id: str = field(default="", metadata=_meta(required="dispatch.app.attachment_id"))
    seat_handle: str = ""


@dataclass(frozen=True)
class WorktreePayload:
    """`worktree_action.payload`."""

    seat_handle: str = ""
    writer_seats: Optional[List[str]] = None
    provision: bool = False
    primary_writer: Optional[str] = None
    base_commit: Optional[str] = None
    expected_base_commit: str = ""
    expected_patch_sha256: str = ""
    enabled: bool = True


@dataclass(frozen=True)
class WorktreeActionRequest(DispatchRequest):
    """`worktree_action`: per-seat git worktrees (`subaction` in `WORKTREE_SUBACTIONS`)."""

    subaction: str = ""
    seat_handle: str = ""
    payload: WorktreePayload = field(default_factory=WorktreePayload)

    @property
    def op(self) -> str:
        return self.subaction.strip().lower() or "list"

    @property
    def seat(self) -> str:
        return (self.seat_handle or self.payload.seat_handle).strip()

    def check(self) -> None:
        if self.op not in WORKTREE_SUBACTIONS:
            raise DispatchInputError(t("dispatch.app.worktree_invalid", operation=_quoted(self.op)))


@dataclass(frozen=True)
class WorkflowPayload:
    """`workflow_action.payload`."""

    workflow_id: str = ""
    kind: str = ""
    objective: str = ""
    acceptance_criteria: str = ""
    builder_seat: str = ""
    verifier_seat: str = ""
    goal_id: str = ""
    budget: Optional[Dict[str, Any]] = None
    verifier_budget: Optional[Dict[str, Any]] = None
    steps: Optional[List[Any]] = None
    reason: str = ""
    target_seat: str = ""
    target_provider: str = ""
    source_seat: str = ""
    diff_ref: Any = None
    test_evidence: Any = None
    workspace_payload: Any = None
    enabled: bool = True


@dataclass(frozen=True)
class WorkflowActionRequest(DispatchRequest):
    """`workflow_action`: builder/verifier workflows (`subaction` in `WORKFLOW_SUBACTIONS`)."""

    subaction: str = ""
    seat_handle: str = ""
    prompt: str = ""
    wait_seconds: int = field(default=0, metadata=_meta(description=(
        f"Wait up to {MAX_WORKFLOW_WAIT_SECONDS} seconds for a started, resumed or verifying workflow.")))
    payload: WorkflowPayload = field(default_factory=WorkflowPayload)

    @property
    def op(self) -> str:
        return self.subaction.strip().lower() or "list"

    @property
    def wait_budget(self) -> int:
        """Seconds the dispatch waits for the workflow run (0 unless it starts, resumes or verifies one)."""
        if self.op not in WORKFLOW_WAIT_SUBACTIONS:
            return 0
        return max(0, min(MAX_WORKFLOW_WAIT_SECONDS, self.wait_seconds))

    def check(self) -> None:
        if self.op not in WORKFLOW_SUBACTIONS:
            raise DispatchInputError(t("dispatch.app.workflow_invalid", operation=_quoted(self.op)))


@dataclass(frozen=True)
class SchedulePayload:
    """`schedule_action.payload` (`expr`: an ISO time or epoch seconds for `once`, a cron line otherwise)."""

    schedule_id: str = ""
    seat_handle: str = ""
    kind: str = ""
    expr: Optional[Union[str, float]] = None
    prompt: str = ""
    budget: Optional[Dict[str, Any]] = None
    missed_policy: str = ""
    enabled: bool = True


@dataclass(frozen=True)
class ScheduleActionRequest(DispatchRequest):
    """`schedule_action`: the room's schedules (`subaction` in `SCHEDULE_SUBACTIONS`)."""

    subaction: str = ""
    seat_handle: str = ""
    prompt: str = ""
    payload: SchedulePayload = field(default_factory=SchedulePayload)

    @property
    def op(self) -> str:
        return self.subaction.strip().lower() or "list"

    def check(self) -> None:
        if self.op not in SCHEDULE_SUBACTIONS:
            raise DispatchInputError(t("dispatch.app.schedule_invalid", operation=_quoted(self.op)))


@dataclass(frozen=True)
class InstanceActionRequest(DispatchRequest):
    """`instance_action` (global): provider-instance CRUD; env overlays carry secrets only as references."""

    subaction: str = ""
    instance_id: str = field(default="", metadata=_meta(pattern="^[a-z0-9][a-z0-9_-]{0,47}$"))
    driver: str = field(default="", metadata=_meta(enum=sorted(DRIVER_SPECS)))
    label: str = field(default="", metadata=_meta(maxLength=60))
    config: Optional[Dict[str, Any]] = None
    env: Optional[List[Dict[str, Any]]] = field(default=None, metadata=_meta(**_ENV_ITEMS))
    enabled: bool = True

    @property
    def op(self) -> str:
        return self.subaction.strip().lower() or "list"

    def check(self) -> None:
        """Pure checks before any write; messages name fields and env entry names only, never a value."""
        if self.op not in INSTANCE_SUBACTIONS:
            raise DispatchInputError(t("dispatch.app.instance.subaction", subaction=_quoted(self.op)))
        if self.op == "list":
            return
        if not is_valid_instance_id(self.instance_id):
            raise DispatchInputError(t("dispatch.app.id_invalid", field="instance_id"))
        if self.op != "save":
            return
        try:
            validate_instance(instance_id=self.instance_id, driver=self.driver, label=self.label,
                              config=self.config, env=self.env, enabled=self.enabled)
        except ValueError as exc:
            raise DispatchInputError(t("instance.invalid", detail=redact_text(str(exc))[:300])) from None


@dataclass(frozen=True)
class SearchRequest(DispatchRequest):
    """`search`: full-text search over the events of every room, or of `room_id` (`concile/search.py`).

    `query` is plain text: words and `"quoted phrases"`, all of which must occur; FTS5 operators are literal text.
    """

    query: str = field(default="", metadata=_meta(required="search.query_empty"))
    kinds: Optional[List[str]] = field(default=None, metadata=_meta(
        items={"type": "string", "enum": sorted(VALID_EVENT_KINDS)}, maxItems=len(VALID_EVENT_KINDS)))
    limit: int = field(default=DEFAULT_LIMIT, metadata=_meta(minimum=1, maximum=MAX_LIMIT))
    offset: int = field(default=0, metadata=_meta(minimum=0, maximum=MAX_OFFSET))

    def check(self) -> None:
        try:
            parse_query(self.query)
        except SearchQueryError as exc:
            raise DispatchInputError(str(exc)) from None
        for kind in self.kinds or ():
            if kind not in VALID_EVENT_KINDS:
                raise DispatchInputError(t("search.kind_invalid", kind=_quoted(kind)))
        if not 1 <= self.limit <= MAX_LIMIT or not 0 <= self.offset <= MAX_OFFSET:
            raise DispatchInputError(t("search.page_invalid", max_limit=MAX_LIMIT, max_offset=MAX_OFFSET))


@dataclass(frozen=True)
class ExportRoomRequest(DispatchRequest):
    """`export_room`: the room as a versioned JSON document (`concile/room_io.py`)."""

    def check(self) -> None:
        if not self.room_id.strip():
            raise DispatchInputError(t("dispatch.app.id_invalid", field="room_id"))


@dataclass(frozen=True)
class ExportRoomChunkRequest(DispatchRequest):
    """`export_room_chunk`: one byte range of the room's export document, base64, with its total size and SHA-256.

    App tool results are capped (Antigravity: 1 MiB), so the UI downloads a large export in chunks. Every chunk is
    cut from the same document: the first reply names its `exported_at`, and the later requests pass it back.
    """

    byte_offset: int = field(default=0, metadata=_meta(minimum=0, maximum=MAX_DOCUMENT_BYTES))
    chunk_bytes: int = field(default=MAX_CHUNK_BYTES, metadata=_meta(minimum=MIN_CHUNK_BYTES, maximum=MAX_CHUNK_BYTES))
    exported_at: Optional[float] = field(default=None, metadata=_meta(
        minimum=0, description="`exported_at` of the first chunk's reply; omit it for the first chunk."))

    def check(self) -> None:
        if not self.room_id.strip():
            raise DispatchInputError(t("dispatch.app.id_invalid", field="room_id"))
        if not MIN_CHUNK_BYTES <= self.chunk_bytes <= MAX_CHUNK_BYTES or not 0 <= self.byte_offset:
            raise DispatchInputError(t("room_io.chunk_invalid", min_bytes=MIN_CHUNK_BYTES, max_bytes=MAX_CHUNK_BYTES))
        if self.exported_at is not None and not (0 <= self.exported_at < float("inf")):
            raise DispatchInputError(t("room_io.chunk_invalid", min_bytes=MIN_CHUNK_BYTES, max_bytes=MAX_CHUNK_BYTES))


@dataclass(frozen=True)
class ImportRoomRequest(DispatchRequest):
    """`import_room`: create a NEW room from an export document (`room_id` only scopes the request journal)."""

    document: str = field(default="", metadata=_meta(
        required="room_io.not_json", maxLength=MAX_DOCUMENT_BYTES,
        description="The JSON text of an `export_room` document (UTF-8, at most 8 MiB)."))

    def check(self) -> None:
        if len(self.document.encode("utf-8")) > MAX_DOCUMENT_BYTES:
            raise DispatchInputError(t("room_io.too_large", limit=MAX_DOCUMENT_BYTES))


REQUEST_TYPES: Dict[str, Type[DispatchRequest]] = {
    "send": SendChatRequest,
    "request_status": RequestStatusRequest,
    "discuss": DiscussRequest,
    "create_room": CreateRoomRequest,
    "delete_room": DeleteRoomRequest,
    "update_room": UpdateRoomRequest,
    "set_room_flags": SetRoomFlagsRequest,
    "fork_room": ForkRoomRequest,
    "copy_room": CopyRoomRequest,
    "confirm_goal": ConfirmGoalRequest,
    "work_create": WorkCreateRequest,
    "work_update": WorkUpdateRequest,
    "work_review": WorkReviewRequest,
    "work_team": WorkTeamRequest,
    "work_link": WorkLinkRequest,
    "work_forward": WorkForwardRequest,
    "work_check": WorkScheduleRequest,
    "request_context_gap": RequestContextGapRequest,
    "update_seats": UpdateSeatsRequest,
    "set_access_all": SetAccessAllRequest,
    "record_decision": RecordDecisionRequest,
    ROOM_STEER_DISPATCH_ACTION: SteerRequest,
    "steer_seat": SteerRequest,
    "stop_run": StopRunRequest,
    "reset_sessions": ResetSessionsRequest,
    "set_locale": SetLocaleRequest,
    "resolve_interaction": ResolveInteractionRequest,
    "reconcile_goals": ReconcileGoalsRequest,
    "upload_attachment": UploadAttachmentRequest,
    "delete_attachment": DeleteAttachmentRequest,
    "worktree_action": WorktreeActionRequest,
    "workflow_action": WorkflowActionRequest,
    "schedule_action": ScheduleActionRequest,
    "instance_action": InstanceActionRequest,
    "search": SearchRequest,
    "export_room": ExportRoomRequest,
    "export_room_chunk": ExportRoomChunkRequest,
    "import_room": ImportRoomRequest,
}
DISPATCH_ACTIONS: List[str] = list(REQUEST_TYPES)


# ---------------------------------------------------------------------- validator

_NONE_TYPE = type(None)
_FieldSpec = Tuple[str, Any, Dict[str, Any]]  # (name, resolved annotation, metadata)
_SPECS: Dict[type, Tuple[_FieldSpec, ...]] = {}


def _field_specs(cls: type) -> Tuple[_FieldSpec, ...]:
    """The resolved fields of a request dataclass (cached; `typing.get_type_hints` is not free)."""
    specs = _SPECS.get(cls)
    if specs is None:
        hints = typing.get_type_hints(cls)
        specs = tuple((f.name, hints[f.name], dict(f.metadata)) for f in dataclasses.fields(cls))
        _SPECS[cls] = specs
    return specs


def _json_type(tp: Any) -> str:
    """The JSON type a value of `tp` must have, for messages (`string`, `array of string`, ...)."""
    origin, args = typing.get_origin(tp), typing.get_args(tp)
    if origin is Union:
        return " or ".join(_json_type(a) for a in args if a is not _NONE_TYPE)
    if origin in (list, List):
        return f"array of {_json_type(args[0])}" if args and args[0] is not Any else "array"
    if origin in (dict, Dict) or dataclasses.is_dataclass(tp):
        return "object"
    return {str: "string", int: "integer", float: "number", bool: "boolean"}.get(tp, "value")


def _wrong_type(path: str, tp: Any) -> DispatchInputError:
    return DispatchInputError(t("dispatch.app.field_type", field=path, expected=_json_type(tp)))


def _convert(value: Any, tp: Any, path: str, strict: bool) -> Any:
    """`value` checked against `tp` (a nested object is parsed into its dataclass); raises on a wrong type."""
    if tp is Any:
        return value
    origin, args = typing.get_origin(tp), typing.get_args(tp)
    if origin is Union:
        if value is None and _NONE_TYPE in args:
            return None
        options = [arg for arg in args if arg is not _NONE_TYPE]
        if len(options) == 1:  # `Optional[T]`: T's own error names the offending element
            return _convert(value, options[0], path, strict)
        for arg in options:
            try:
                return _convert(value, arg, path, strict)
            except DispatchInputError:
                continue
        raise _wrong_type(path, tp)
    if origin in (list, List):
        if not isinstance(value, list):
            raise _wrong_type(path, tp)
        item = args[0] if args else Any
        return [_convert(v, item, f"{path}[{i}]", strict) for i, v in enumerate(value)]
    if origin in (dict, Dict):
        if not isinstance(value, dict):
            raise _wrong_type(path, tp)
        return value
    if dataclasses.is_dataclass(tp):
        if not isinstance(value, dict):
            raise _wrong_type(path, tp)
        return _build(tp, value, f"{path}.", strict)
    if tp is bool:
        ok = isinstance(value, bool)
    elif tp is int:
        ok = isinstance(value, int) and not isinstance(value, bool)
    elif tp is float:
        ok = isinstance(value, (int, float)) and not isinstance(value, bool)
    else:
        ok = isinstance(value, tp)
    if not ok:
        raise _wrong_type(path, tp)
    return value


def _missing(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip()) or (isinstance(value, list) and not value)


_R = TypeVar("_R")


def _build(cls: Type[_R], data: Mapping[str, Any], prefix: str, strict: bool) -> _R:
    """An instance of the dataclass `cls` from the JSON object `data` (unknown keys: see `parse_request`)."""
    specs = _field_specs(cls)
    known = {name for name, _tp, _meta in specs}
    unknown = sorted(str(key) for key in data if key not in known)
    if unknown:
        names = ", ".join(redact_text(prefix + name)[:60] for name in unknown[:8])
        if strict:
            raise DispatchInputError(t("dispatch.app.field_unknown", field=names))
        logger.debug("dispatch input: ignoring unknown fields %s", names)
    values: Dict[str, Any] = {}
    for name, tp, meta in specs:
        raw = data.get(name)
        if raw is not None:
            values[name] = _convert(raw, tp, prefix + name, strict)
        if meta.get("required") and _missing(values.get(name)):
            raise DispatchInputError(t(meta["required"], field=prefix + name))
    return cls(**values)


def parse_request(action: str, payload: Mapping[str, Any], *, strict: bool = False) -> DispatchRequest:
    """The typed request for `action` from its `concile_app_dispatch` arguments; raises `DispatchInputError`.

    `action` is the normalized action name (the payload's own `action` key is not re-read). Unknown fields are
    ignored and logged (today's behavior), or refused with `strict=True`.
    """
    cls = REQUEST_TYPES.get(action)
    if cls is None:
        raise DispatchInputError(t("dispatch.app.action_invalid", action=_quoted(action)))
    request = _build(cls, {**payload, "action": action}, "", strict)
    request.check()
    return request


# ---------------------------------------------------------------------- MCP input schema (derived)


def _schema_of(tp: Any) -> Dict[str, Any]:
    origin, args = typing.get_origin(tp), typing.get_args(tp)
    if origin is Union:
        options = [a for a in args if a is not _NONE_TYPE]
        if len(options) == 1:
            return _schema_of(options[0])
        return {"anyOf": [_schema_of(a) for a in options]}
    if origin in (list, List):
        item = args[0] if args else Any
        return {"type": "array", **({} if item is Any else {"items": _schema_of(item)})}
    if origin in (dict, Dict) or dataclasses.is_dataclass(tp):
        # A nested request object (`payload`) is advertised opaque: its fields differ per action and subaction.
        return {"type": "object"}
    if tp is Any:
        return {}
    return {"type": _json_type(tp)}


def field_schema(tp: Any, meta: Mapping[str, Any]) -> Dict[str, Any]:
    """The JSON schema of one request field: derived from its annotation, extended by its metadata."""
    return {**_schema_of(tp), **meta.get("schema", {})}


def dispatch_input_schema() -> Dict[str, Any]:
    """The `concile_app_dispatch` input schema: the union of every request's fields (one schema per name)."""
    properties: Dict[str, Any] = {"action": {"type": "string", "enum": list(DISPATCH_ACTIONS)}}
    owners: Dict[str, str] = {}
    for action, cls in REQUEST_TYPES.items():
        for name, tp, meta in _field_specs(cls):
            if name == "action":
                continue
            schema = field_schema(tp, meta)
            if name in properties and properties[name] != schema:
                raise TypeError(f"dispatch field `{name}` of `{action}` disagrees with `{owners[name]}`: "
                                f"{schema} != {properties[name]}")
            properties.setdefault(name, schema)
            owners.setdefault(name, action)
    return {"type": "object", "properties": properties, "required": ["action"], "additionalProperties": False}


# ---------------------------------------------------------------------- the turn engine's request


@dataclass(frozen=True)
class SendRequest:
    """One user turn for the turn engine (`TurnDispatcher.send_message`, `TurnService.send_message`).

    Built by the dispatch handlers (`send`, `discuss`), the `/workflow` resume, interaction resumption and
    scheduled jobs. `wait_seconds` waits for the run (for an Autopilot session: the session); `reserved_request`
    is the `(client_request_id, scope)` the dispatch journal already reserved; `client_request_id` asks the
    turn engine to reserve its own journal entry (scheduled jobs, interaction resumption).
    """

    room_id: str
    prompt: str
    mode: str = "chat"
    explicit_targets: Optional[Sequence[str]] = None
    attachment_ids: Optional[Sequence[str]] = None
    timeout: Optional[int] = None
    wait_seconds: int = 0
    client_request_id: Optional[str] = None
    scheduled_limits: Optional[Dict[str, float]] = None
    work_check_id: str = ""
    work_resume: Optional[Union[WorkUpdateRequest, WorkReviewRequest, WorkTeamRequest]] = None
    confirmed_resume_revision: Optional[int] = None
    reserved_request: Optional[Tuple[str, str]] = None
    workflow_id: str = ""
    workflow_verifier: str = ""
    workflow_verify_only: bool = False
    auto_mode: Optional[str] = None
    expected_auto_mode: Optional[str] = None
    expected_auto_max_rounds: Optional[int] = None
