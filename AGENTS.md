# Vibe Session Hub

## Code Review Rules

### Evidence and findings

- Review the current PR diff and trace changed behavior from its entry point through affected callers, persisted data, and downstream consumers. Use the PR description, linked requirements, relevant tests and fixtures, and available CI results to verify the affected scenario.
- Report only actionable regressions introduced by the PR with a concrete trigger and meaningful impact. Check existing review threads for duplicate findings and account for intended behavior changes described in the PR. Treat missing evidence as a limitation and report a defect only when the available evidence supports it.
- Write findings in the language of the PR. Anchor each finding to the smallest relevant location in the current diff, or identify the exact file or symbol when an inline anchor is unavailable. Describe the conditions that trigger the issue, its impact, and a practical fix when one is apparent. Use synthetic or redacted examples for session data.

### Repository invariants

- **Session data and local service.** Keep source client databases and transcripts read-only. Preserve loopback binding and Host and Origin validation for the local HTTP service, including when a custom port is configured. Respect local-only mode when changing iCloud sync or discovery. Review collector and HTTP changes for unintended writes to source data or disclosure of session content.
- **Index and sync compatibility.** Preserve existing session data and caches during schema migrations. Changes to collector or shard ingestion logic must keep repeated imports safe and preserve per-device shard ownership and manual PR links. Verify search changes against the existing SQLite FTS5 and short CJK query behavior.
- **Shipped macOS app.** Preserve the zero-third-party-dependency runtime on macOS system Python and the no-build frontend. For packaging, startup, or update changes, trace the installed Universal app and LaunchAgent paths alongside the source checkout so Apple Silicon and Intel users can launch or upgrade with their existing state.
