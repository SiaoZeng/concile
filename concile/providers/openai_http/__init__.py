"""OpenAI-compatible HTTP driver (plan v1.1 task 3H): local and remote `/v1` endpoints as seats.

Any server that speaks the OpenAI chat-completions wire format (llama.cpp `llama-server`, MLX servers,
Ollama, vLLM, LM Studio, hosted gateways) runs as a stateless, tool-less seat. Stdlib `urllib` only.

Deliberately import-free: `providers.drivers` imports `config` while `proc_utils` is still initializing,
so this package must not pull in the runtime modules on import.

* `config`: instance config validation (base URL policy, secret reference, non-secret headers, timeouts).
* `client`: the urllib transport (abortable connections, no proxies, no redirects) and the SSE parser.
* `runtime`: the per-instance runtime bound as `Instance.adapter` (model catalog, streaming, cancel).
* `session`: the `SeatSession` that turns one streamed completion into contract events.
* `driver`: the registry driver (`providers.registry.DRIVERS`).
"""
