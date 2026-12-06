"""Provider layer: driver/instance contract, registry, instances, child env, failures, usage, timeouts.

Plan v1.1 Anhang A (task 3A). Deliberately import-free: low-level modules (`redaction`, `proc_utils`,
`db_schema` via migration 004) import leaf modules of this package (`timeouts`, `drivers`,
`instances`, `compat`) without pulling in the adapters that `registry` binds.

Layering (each module only imports the ones above it):

* `base`, `timeouts`: dataclasses and protocols, stdlib only.
* `slash_modes`: per-provider execution modes of the slash commands and provider-native slash data (pure data).
* `drivers`: declarative driver specs (capabilities, config validation, credential sets, ACP flavors,
  default instances). Imported by `proc_utils` for the credential table.
* `compat`, `usage`, `instances`: version compatibility, usage normalization, instance persistence.
* `env`, `failure`: child environment with secret references, failure classification.
* native drivers (`driver_base`, `codex`, `pi`, `acp`, `oneshot_drivers`, `openai_http`): the adapters behind
  the contract.
* `registry`: `DRIVERS`, `build_instance()` and read-only accessors for the orchestrator.
"""
