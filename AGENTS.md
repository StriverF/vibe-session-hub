# Vibe Session Hub

## Release Notes & Changelog Rules

- **Update `CHANGELOG.md` for every user-facing PR.** Any PR that adds a feature, changes UI/UX behavior, improves performance/stability, or fixes a user-visible bug MUST add concise entries under `## [Unreleased]` in `CHANGELOG.md` before merging. Purely internal changes (docs, CI/test-only tweaks, or refactors with no user-visible effect) do not need a changelog bullet.
- **Write in plain, user-friendly Chinese.** Entries in `CHANGELOG.md` are displayed directly to end users inside the in-app Software Update modal (`软件更新`). Write in clear, natural Chinese focused on user-visible behavior and benefits.
  - **Do NOT** copy raw English Git commit subjects (e.g. `feat(...): ...`, `fix(...): ...`) or write English paragraphs.
  - **Do NOT** expose source file paths, internal class/function names, API routes, or low-level implementation details in release bullets.
- **Group by category and split into clean bullets.**
  - Organize items under `### 新增`, `### 优化`, and `### 修复` (plus `### 安全` or `### 移除` when applicable).
  - Format each bullet as `- **简短中文标题**：通俗说明具体变化与使用收益。`, splitting multiple changes into separate bullets instead of one dense paragraph.
- **Release archival and version sync.**
  - Before tagging or dispatching a release (`vX.Y.Z`), ensure `CHANGELOG.md` contains plain-Chinese notes for `X.Y.Z` (either archived under `## [X.Y.Z] - YYYY-MM-DD` with `VERSION` synced to `X.Y.Z`, or freshly updated under `## [Unreleased]` since the previous release tag).
  - The release workflow validates `CHANGELOG.md` with `--require-changelog --require-chinese` before creating tags or building the DMG, blocking release instead of silently falling back to raw Git commit logs.

## Code Review Rules

### Evidence and findings

- Review the current PR diff and trace changed behavior from its entry point through affected callers, persisted data, and downstream consumers. Use the PR description, linked requirements, relevant tests and fixtures, and available CI results to verify the affected scenario.
- Report only actionable regressions introduced by the PR with a concrete trigger and meaningful impact. Check existing review threads for duplicate findings and account for intended behavior changes described in the PR. Treat missing evidence as a limitation and report a defect only when the available evidence supports it.
- Write findings in the language of the PR. Anchor each finding to the smallest relevant location in the current diff, or identify the exact file or symbol when an inline anchor is unavailable. Describe the conditions that trigger the issue, its impact, and a practical fix when one is apparent. Use synthetic or redacted examples for session data.

### Repository invariants

- **Session data and local service.** Keep source client databases and transcripts read-only. Preserve loopback binding and Host and Origin validation for the local HTTP service, including when a custom port is configured. Respect local-only mode when changing iCloud sync or discovery. Review collector and HTTP changes for unintended writes to source data or disclosure of session content.
- **Index and sync compatibility.** Preserve existing session data and caches during schema migrations. Changes to collector or shard ingestion logic must keep repeated imports safe and preserve per-device shard ownership and manual PR links. Verify search changes against the existing SQLite FTS5 and short CJK query behavior.
- **Shipped macOS app.** Preserve the zero-third-party-dependency runtime on macOS system Python and the no-build frontend. For packaging, startup, or update changes, trace the installed Universal app and LaunchAgent paths alongside the source checkout so Apple Silicon and Intel users can launch or upgrade with their existing state.
- **Changelog and release notes.** For PRs that introduce user-visible features, UI/UX changes, or bug fixes, verify that `CHANGELOG.md` (`## [Unreleased]`) is updated with plain-Chinese, user-oriented bullet points grouped under `### 新增` / `### 优化` / `### 修复` rather than English text, raw commit subjects, or dense implementation details.
