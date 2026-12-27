# Claude Code Memory

## Zscaler Certificate Constraint

IMPORTANT: **Never use `urllib` or `urllib.request` for HTTP requests in this codebase.** Machines running this tool may have VPNs like Zscaler installed (varies customer to customer), which intercept HTTPS traffic with a custom root CA. Python's `urllib` uses its own bundled CA store and cannot verify these certificates, causing SSL errors. Always use `curl` via `subprocess.run()` instead — curl uses the system certificate store which includes any customer-installed CAs.

On macOS 26+, when the backend's scan-start reply has `nscurl_enabled: true` (a per-org switch), reports go out through `nscurl_transport.py` first (the next scan starts with that answer, kept in `discovery-cache.json`), because `nscurl` negotiates post-quantum key exchange and also trusts the system keychain. Only a 2xx reply to `nscurl` counts: `curl` repeats a request it was refused, then does the rest of the scan. `nscurl` takes headers as arguments, which every local user can read, so a request that passes the API key to `curl` on stdin (`scan_single_mcp_server.py`, `sweep_connectors.py`) must use `nscurl_transport.send_hiding_key`, which passes the key in a private file.

```python
# WRONG — will fail on Zscaler machines
import urllib.request
urllib.request.urlopen(req)

# CORRECT — uses system cert store
subprocess.run(["curl", "-s", "-X", "POST", "-H", "Content-Type: application/json", "-d", payload, url], ...)
```

## Testing

- Run tests: `python3 -m pytest tests/ -v`
- Tests use real HTTP servers on localhost — no mocking of HTTP clients
- Mock `time.sleep` to avoid slow retry backoff in tests
- Mock `_SENTRY_DSN` to empty string to prevent real Sentry calls in tests

## Architecture

- `ai_tools_discovery.py` — main entry point, orchestrates detection and reporting
- `utils.py` — shared utilities: HTTP sending (curl), queue persistence, Sentry reporting
- `coding_tool_factory.py` — factory pattern for OS-specific tool detectors/extractors
- `coding_tool_base.py` — base classes for extractors

## Git Workflow

- Never commit directly to main — always create feature branch + PR
