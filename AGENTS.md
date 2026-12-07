# Quarry Agent Rules

Production runtime is Rust (`crates/*`, `apps/qy`, `apps/server`). The React/TypeScript SPA in `web/` builds into `web/dist/` and is embedded at compile time.

## Verification
- Run `make check` before finishing (frontend lint/invariants/unit/tsc, `cargo fmt --all --check`, `cargo clippy --workspace --all-targets --locked -- -D warnings`, `cargo test --workspace --all-targets --locked`, repo invariants, presentation links).
- Rebuild `web/dist/` (`cd web && npm run build`) and the native binary (`cargo build --locked --bin qy`) after any `web/src/` change before running Playwright (`make test-browser`).

## Domain Judgment Calls
- **Kernel-first safety**: Read-only classification, write authorization, row caps, and production confirmation belong in `quarry-core`, never solely in CLI, HTTP, or MCP. When classifying an unfamiliar statement or command, fail closed as a write.
- **Draft preservation**: Never silently lose hand-written editor SQL — route every programmatic editor overwrite or clear through `keepDraft()`/`pushHist()` (or open a new tab).
- **Production & Auto-run**: Connections with `production = true` default to Auto-run off; toggling Auto-run never executes SQL or replays pending navigation; environment names (`prod`, `jp`) are labels only.
- **Tab & result isolation**: Overlapping requests are latest-wins per tab (`startReq`/`isCurrentReq`/`endReq`); the grid, status bar, and exports reflect only the active tab's snapshot. Column sort is numeric-aware (3rd click restores original order). Never silently truncate lists.
- **Test layering & scope**: Put pure/API logic in Rust (`crates/*`, `apps/*`) and Vitest (`web/src/**/*.test.ts`); cover user-visible GUI behavior in `tests/test_gui_browser_features.py` (and `tests/test_gui_visual.py` for new chrome). Do not build intentionally excluded capabilities listed in [TESTING.md](TESTING.md).
- **Output hygiene**: Add a `CHANGELOG.md` `[Unreleased]` entry for user-visible changes; keep commits and PR text strictly business-focused.
