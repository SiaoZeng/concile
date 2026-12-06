"""Provider layer: driver/instance contract, registry, instances, child env, failures, usage, timeouts.

Plan v1.1 Anhang A (task 3A). Deliberately import-free: low-level modules (`redaction`, `proc_utils`,
`db_schema` via migration 004) import leaf modules of this package (`timeouts`, `drivers`,
`instances`, `compat`) without pulling in the adapters that `registry` / `legacy_wrappers` bind.

Layering (each module only imports the ones above it):

* `base`, `timeouts`: dataclasses and protocols, stdlib only.
* `slash_modes`: per-provider execution modes of the slash commands and provider-native slash data (pure data).
* `drivers`: declarative driver specs (capabilities, config validation, credential sets, ACP flavors,
  default instances). Imported by `proc_utils` for the credential table.
* `compat`, `usage`, `instances`: version compatibility, usage normalization, instance persistence.
* `env`, `failure`: child environment with secret references, failure classification.
* `legacy_wrappers`: the existing `concile/*_adapter.py` exposed through the contract (strangler).
* `registry`: `DRIVERS`, `build_instance()` and read-only accessors for the orchestrator.
"""
