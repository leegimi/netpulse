# Security & Privacy Policy

NetPulse is engineered as a **100% local, read-only telemetry and public diagnostics aggregator**.

## Hard Privacy Guarantees

1. **Zero Credential Scraping**: NetPulse never reads browser cookies, never automates web logins, and never extracts OAuth or session tokens from third-party applications.
2. **Zero Prompt or Code Storage**: Local telemetry indexers (`~/.codex`, `~/.gemini/antigravity`) read only numeric token counts, model/effort metadata, timestamps, and rate-limit snapshots. Conversation prompts, responses, and source code are never stored in SQLite.
3. **Zero Silent Background Cloud Polling**: Network probes, speedtests, local benchmarks, IP reputation lookups, and public X announcement fetches are strictly manual on-demand actions.
4. **Zero Phone-Home Telemetry**: NetPulse contains no analytics beacons, crash reporters, or third-party tracking scripts.
5. **Strict Localhost Isolation**: The server binds to `127.0.0.1:8765` and rejects all non-loopback HTTP requests with `403 Forbidden`.
6. **Restricted Local Benchmark Sandbox**: Local evaluation of benchmark answers runs inside an isolated Python AST sandbox with `import`, `global`, `nonlocal`, filesystem, and network operations disallowed.
7. **Masked Optional API Keys**: Optional third-party IP reputation API keys (Scamalytics, AbuseIPDB, IPQS, IPinfo) are stored only in your local SQLite database and are never returned in plaintext to browser API responses.

## Reporting a Vulnerability

If you discover a security or privacy issue, please report it privately using **GitHub Security Advisories** on this repository (`Security` tab -> `Report a vulnerability`), rather than opening a public issue.
