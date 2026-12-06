# Agent instructions for the Concile repository

Read `CONTRIBUTING.md` and the workspace skill `.agents/skills/concile-dev/SKILL.md` before you change code.

Non-negotiables:

- **Runtime:** stdlib-only Python 3.9+ (`concile/`, `concile_server.py`). Developer tools go in `pyproject.toml` dependency groups only.
- **Stdout:** MCP stdio JSON-RPC owns stdout. Log through `concile.log.get_logger()`, which writes to stderr. Never swallow exceptions silently.
- **Fail closed:** never advertise or fall back to a more permissive access mode than the provider can enforce.
- **i18n:** every user-facing string needs EN, DE and zh-TW entries (`concile/i18n.py`, `ui/src/i18n.ts`).
- **UI:** after editing `ui/src`, run `npm --prefix ui run check` and commit the rebuilt `ui/dist/concile.html`. CSP `default-src 'none'` forbids external URLs and `eval`.
- **Version:** the single source is `concile/__init__.py`. Change it with `scripts/bump_version.py`.
- **Done means:** `uvx ruff check …`, `uv run --python 3.9 --no-project python scripts/lint_gate.py` (ratchet: blind/silent `except` counts may only fall), `compileall` under Python 3.9, `npm --prefix ui run check` and the full pytest suite are all green.
