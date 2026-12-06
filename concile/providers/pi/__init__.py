"""Pi Coding Agent (`pi --mode rpc`) driver (plan v1.1 task 3E).

* `protocol`: wire constants, the Pi codec for `providers.transport.JsonRpcConnection`, the access policy,
  binary discovery, record helpers and per-turn usage summation. Imports no adapter.
* `driver`: the native `ProviderDriver` and `SeatSession` of the `pi` driver over the instance's
  `concile.pi_adapter.PiAdapter` (which keeps the warm process pool until task 3J).

Deliberately import-free: `concile.pi_adapter` imports `protocol`, and `driver` imports `concile.pi_adapter`.
"""
