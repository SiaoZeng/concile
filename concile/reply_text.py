"""Keep the control fields of a finished reply independent of its display budget."""

from __future__ import annotations

import re
from typing import Any, Dict, Iterator, Tuple

from concile.redaction import redact_text


_STATUS_TAG_RE = re.compile(
    r"`?\[CONCILE_STATUS\s+([^\]]+)\]`?",
    re.IGNORECASE,
)
_KV_RE = re.compile(
    r'([a-z_]+)\s*=\s*(?:"([^"]*)"|\'([^\']*)\'|([^\s\]]+))',
    re.IGNORECASE,
)

_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_INDENT = re.compile(r"^ {0,3}(?: |\t)")


def control_lines(text: str) -> Iterator[Tuple[str, bool]]:
    """Retain source positions. Indented examples and fenced code carry no control authority."""
    fence = ""
    for line in text.splitlines(keepends=True):
        edge = _FENCE.match(line)
        visible = not fence and not edge and not _INDENT.match(line)
        if edge:
            if not fence:
                fence = edge[1]
            elif edge[1].startswith(fence) and not line[edge.end():].strip():
                fence = ""
        yield line, visible


def control_text(text: str) -> str:
    """Hide code from explicit markers as well as implicit mention-based routing."""
    return "".join(line if visible else ".\n" for line, visible in control_lines(text))


def status_fields(text: str) -> Dict[str, str]:
    """The last complete status marker wins. Only the seat knows which targets are enabled."""
    last = None
    for match in _STATUS_TAG_RE.finditer(text):
        last = match
    fields: Dict[str, str] = {}
    if last:
        for kv in _KV_RE.finditer(last.group(1)):
            key = kv.group(1).lower()
            if key in ("status", "to", "reason"):
                fields[key] = next(value for value in kv.groups()[1:] if value is not None).strip()
    return fields


def keep_ends(text: str, limit: int) -> str:
    """Keep both the context and the final request within a display budget."""
    if len(text) <= limit:
        return text
    if limit < 64:
        return text[-limit:] if limit > 0 else ""
    head = (limit - 48) // 2
    marker = f"\n... [truncated {len(text) - 2 * head} chars] ...\n"
    return text[:head] + marker + text[-head:]


def bounded_reply(text: str) -> Dict[str, Any]:
    """Redact before slicing. Preserve the true tail for heuristic routing and human review."""
    clean = redact_text(text) if text else ""
    limit = 120_000
    if len(clean) <= limit:
        return {"response": clean}
    visible = control_text(clean)
    tail = clean.rstrip().rpartition("\n")[2]
    # A cut can hide an opening fence. Earlier valid markers must not authorize
    # a control block that was inside code in the original reply.
    hidden = _STATUS_TAG_RE.fullmatch(tail.strip()) and not visible.rstrip().endswith(tail)
    return {"response": keep_ends(clean, limit), "status_fields": {} if hidden else status_fields(visible)}
