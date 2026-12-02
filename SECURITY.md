# Security Policy

## Security Architecture

**Antigravity Quota Pace** is designed with a minimal local attack surface:
- **Zero network access:** Never opens sockets, makes HTTP requests, or sends telemetry.
- **Zero credential access:** Never reads OAuth tokens, cookies, API keys, or browser profiles.
- **Local-only files:** Reads only the conversation transcript path passed by Antigravity hooks and writes only its own JSON state + `.lock` file (`$PLUGIN_DATA/quota_tracker.json` or `~/.gemini/config/quota_tracker.json`).
- **Prompt/transcript poisoning defense:** Explicitly ignores `USER_INPUT`, `PLANNER_RESPONSE`, `THOUGHT`, and `read_file` outputs so untrusted code or prose containing `[quota]` examples cannot manipulate quota state.

## Reporting a Vulnerability

If you discover a security issue (such as a state-poisoning bypass, path traversal, or lockfile issue), please open a private security advisory via GitHub Security Advisories on this repository rather than filing a public issue with exploit details.
