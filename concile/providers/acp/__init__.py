"""Generic ACP (Agent Client Protocol v1) driver with per-agent flavors (plan v1.1 task 3F, pattern M5).

Layout (each module only imports the ones above it):

* `flavors`: the per-agent differences as data plus the one place that tells agents apart (configured
  flavor, refined by the `initialize` response: Hermes is recognised by `agentInfo.name`, not by a name).
  Pure data; `providers.drivers` imports it for the declarative capabilities and credential table.
* `wire`: parsing of ACP payloads (content blocks, commands, session config options, capabilities).
* `policy`: the fail-closed access policy and the decisions of the `session/request_permission` bridge.
* `adapter`: `AcpClient` (one agent process on the shared `JsonRpcConnection`) and `AcpAdapter` (the
  per-instance adapter that keeps one client per seat).
* `session`: `AcpProviderDriver` and the native `AcpSeatSession` behind `Instance.open_session`.

This package stays import-free: `providers.drivers` (imported by `proc_utils`, which the adapter imports)
loads `flavors` through it, so importing the adapter here would be a cycle.
"""
