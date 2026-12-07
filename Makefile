.PHONY: check build test test-browser seed install browser-install preview-hosted

# Canonical pre-PR verification gate across frontend, Rust, and repository invariants.
check:
	cd web && npm run lint && npm run test:unit && npx tsc -b
	cargo fmt --all --check
	cargo clippy --workspace --all-targets --locked -- -D warnings
	cargo test --workspace --all-targets --locked
	python3 -m unittest discover -s tests -p test_repo_invariants.py
	python3 scripts/check_presentation.py

# Build embedded frontend assets and the native Rust CLI/workbench binary.
build:
	cd web && npm run build
	cargo build --locked -p quarry-cli

# Native Rust workspace test suite.
test:
	cargo test --workspace --all-targets --locked

# Manual hosted GUI preview with disposable demo data; no Console login needed.
preview-hosted:
	cd web && npm run build
	python3 scripts/preview_hosted.py $(PREVIEW_ARGS)

# Browser-driven GUI frontend tests against the native binary (needs playwright + chromium + a DB).
test-browser:
	python3 -m pytest tests/test_gui_browser.py tests/test_gui_react_app.py tests/test_gui_browser_features.py tests/test_gui_visual.py -m browser -q

# One-time: download the headless browser for the browser suite.
browser-install:
	python -m playwright install chromium

# One-time local setup: create + seed the test database.
seed:
	createdb quarry_test 2>/dev/null || true
	psql "$${QUARRY_TEST_DB_URL:-postgresql://localhost:5432/quarry_test}" -f tests/seed.sql

# Install Python dependencies for the Playwright browser test harness.
install:
	python -m pip install pytest playwright
