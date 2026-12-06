"""Codex driver package (plan v1.1 task 3D): everything that names or speaks the Codex app-server protocol.

Deliberately import-free (like `concile.providers`), so leaf modules load without the adapter. Layering:

* `cli`: binary discovery, transport ids, thread names, i18n keys (the Codex provider literals, G-arch).
* `policy`: access modes -> Codex sandbox (fail closed).
* `_generated/app_server_protocol`: digest of `codex app-server generate-json-schema` of the installed CLI
  (`scripts/gen_codex_protocol.py`); `protocol`: runtime checks against it.
* `session`: the native `CodexSeatSession` (typed events, `Usage`, `ProviderFailure`) over `concile.codex_adapter`.
* `driver`: `CodexProviderDriver`, registered for the `codex` kind in `providers.registry.DRIVERS`.
"""
