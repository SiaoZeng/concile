"""The orchestrator's control-plane services (plan task 4D).

Each module holds one service class with constructor injection; services name their collaborators by the
`typing.Protocol` ports in `ports` and share only the kernel in `runtime`. `concile/orchestrator.py` is the
composition root that wires them and the facade the server, the worker and the tests call. The service map
is in `docs/ARCHITECTURE.md`.
"""
