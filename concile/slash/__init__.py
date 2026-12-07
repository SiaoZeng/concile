"""The built-in slash-command registry (plan task 4F, P2-9).

Every built-in command is one `SlashCommandSpec` (`spec.py`) declared in the module of its domain (`goal`,
`session`, `turn`, `schedule`, `worktree`, `settings`, `info`, `workflow`, `native_ui`): catalog and help
metadata, argument parser, Concile handler, prompt mandate and gates. `registry.py` collects them in catalog
order (the order of `providers.slash_modes.PROVIDER_MODES`) and is the one source the parser, the catalog, the
dispatch validator, the prompt formatter (`concile.slash_commands`) and `SlashService` read.
"""
