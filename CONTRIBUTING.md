# Contributing to Antigravity Quota Pace

Thank you for contributing! This project intentionally stays **zero-dependency (Python 3.9+ standard library only)** and **strictly compliant** with Google Antigravity's documented customization surfaces (`hooks.json`, `plugin.json`, `rules/`, `skills/`, `statusLine`).

## Local Setup & Verification

No virtual environment or pip install is needed:

```bash
# Run full unit, integration, schema & concurrency tests
python3 -m unittest discover -s tests -v

# Run the deterministic 7-day replay & latency/concurrency benchmark
python3 scripts/quota_tracker.py simulate
python3 scripts/quota_tracker.py benchmark

# Verify Python 3.9 compatibility (if available, e.g. macOS /usr/bin/python3)
/usr/bin/python3 -m unittest discover -s tests -v
```

## Design Guardrails
1. **Zero external dependencies:** Only Python 3.9+ standard library imports in `scripts/quota_tracker.py` and `tests/`.
2. **Fail-open hooks:** Lifecycle hooks (`--hook-*`) must never crash an active Antigravity conversation even on malformed stdin, env vars, or corrupt state files.
3. **Cross-platform safety:** Keep macOS, Linux, and Windows compatibility (`fcntl` + `msvcrt` locking, `Path`, retry-safe `os.replace`).
4. **ToS compliance:** Never add code that reads OAuth tokens/credentials, patches Antigravity binaries, proxies inference endpoints, or polls backend APIs.
5. **Regression tests required:** Every bug fix or new parser pattern should include a test in `tests/test_quota_tracker.py`.
