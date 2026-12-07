# Testing

Run `make check` for all fast frontend, Rust, and repository invariant checks.
Run `cd web && npm run build` before `cargo build` or Playwright browser tests:

```sh
QUARRY_RUST_BINARY="$PWD/target/debug/qy" python3 -m pytest \
  tests/test_gui_browser.py tests/test_gui_react_app.py \
  tests/test_gui_browser_features.py tests/test_gui_visual.py -m browser -q
```

## GUI feature matrix

User-visible GUI behaviors are covered by `tests/test_gui_browser.py`, `tests/test_gui_browser_features.py`, `tests/test_gui_react_app.py`, `tests/test_gui_visual.py`, and Vitest unit tests under `web/src/**/*.test.ts`.
Static invariants (design tokens, registered `qy_*` storage keys, direct SQL write-site guards, `react-hooks/exhaustive-deps`, crate layering, regex caching, and frontend-to-backend `/api/*` route parity) are enforced automatically in `web/scripts/check-invariants.mjs`, `web/eslint.config.js`, `crates/quarry-service/tests/architecture_invariants.rs`, and `tests/test_repo_invariants.py`.

### Intentionally excluded capabilities

| Region | Excluded capability | Rationale |
|---|---|---|
| assistant | GUI model-settings form, auto-executing SQL from chat, auto-sending result rows | CLI-managed config; explicit Run and inline Restore are the only execution/edit paths |
| platform | Shared SQL library or cloud cross-device personal history sync | Hosted records stay in browser storage; native workbench uses local SQLite |
| SQLite | Creating/importing DB files, remote URLs, attached DBs, schema editing | Opens configured existing local files only |
| toolbar | Arbitrary row-limit input beyond `100 / 500 / 2000 / 5000` | Presets keep query bounds predictable |
| grid | Record links for JOINs, aggregates, computed/aliased projections, or nullable/absent unique keys | Conservative single-table primary/unique-key links only |
| grid/images | Automatic image preview opt-in across future results | Explicit per-column consent scoped to the current result only |
