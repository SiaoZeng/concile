# Contributing to Concile

Thank you for contributing to **Concile**! This guide covers our architecture invariants, development workflow, and verification requirements.

---

## Core Engineering Invariants

1. **Zero External Python Runtime Dependencies:** Everything in `concile/` and `concile_server.py` MUST run on pure **Python 3.9+ standard library** (verify with `/usr/bin/python3 -m compileall -q concile concile_server.py`).
2. **Strictly Acyclic Module DAGs:** Both `concile/*.py` and `ui/src/*.ts` MUST stay circular-import free and respect facade size budgets (enforced automatically by `tests/test_concile_perf.py::test_stage3_acyclic_module_dag_and_facade_budgets`).
3. **CSP `default-src 'none'` UI Bundle:** `ui/dist/concile.html` MUST remain a self-contained single-file HTML bundle with zero external URLs, zero external fonts (KaTeX renders MathML-only), and zero `eval` / `new Function`.
4. **Fail-Closed Security & Access Policies:** Never claim `read-only` or `workspace-edit` for a provider without a verified enforcement boundary; never weaken symlink, path-traversal, origin/host, or secret-redaction checks.
5. **Multilingual Consistency (`EN` / `DE` / `zh-TW`):** User-facing UI strings belong in `ui/src/i18n.ts`, backend messages in `concile/i18n.py`, and keys the server names for the UI (config labels, reason codes) in the shared catalog `concile/i18n_shared.json`, across all three locales (`en`, `de`, `zh-TW`).
6. **Zero Personal Paths or SQLite Data:** Never commit `.db`/`.sqlite` files, local sockets, API keys, or machine-specific home paths (`/Users/...`, `/home/...`).

---

## Development Setup & Verification

```bash
# 1. Install UI dependencies and the matching Chromium for browser tests
npm --prefix ui ci
ui/node_modules/.bin/playwright install chromium

# 2. Rebuild the single-file UI bundle after editing ui/src/*
npm --prefix ui run check

# 3. Verify Python 3.9 syntax & bytecode compatibility
/usr/bin/python3 -m compileall -q concile concile_server.py

# 4. Run the full regression & E2E UI/UX test suite (CI verifies Python 3.9 via uv, 3.12 & 3.13)
uv run --python 3.9 --no-project --with pytest pytest -W error::pytest.PytestUnhandledThreadExceptionWarning tests/ -q
```

---

The Chromium job rejects skipped UI tests and loads the UI from a wheel built via the source distribution. The timing job needs the Git history containing the commit in `tests/bench_baseline.json`. Run it locally with `uv run --python 3.9 --no-project --with pytest pytest -W error::UserWarning tests/test_concile_bench.py::test_benchmark_timing_ab_against_baseline_commit`.

## Pull Request Checklist

- [ ] `npm --prefix ui run build` succeeds and `ui/dist/concile.html` is up to date if `ui/src/` changed.
- [ ] `/usr/bin/python3 -m compileall -q concile concile_server.py` passes with 0 errors.
- [ ] `uv run --python 3.9 --no-project --with pytest pytest -W error::pytest.PytestUnhandledThreadExceptionWarning tests/ -q` passes completely (including DAG, i18n, SEP-1865, KaTeX parity, and security tests).
- [ ] No hardcoded personal paths, credentials, or SQLite database files are staged.
- [ ] Documentation (`README.md`, `README.de.md`, `README.zh-TW.md`, `CHANGELOG.md`, `docs/`) updated for user-facing changes.
