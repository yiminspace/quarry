"""Shared test fixtures + markers for the Quarry browser suite.

Every browser test drives the real native Rust `qy` binary (built via
`cargo build --locked --bin qy` or pointed to by `QUARRY_RUST_BINARY`) with
the React workbench embedded from `web/dist/`.

DB-backed tests need a reachable Postgres with a `quarry_test` database seeded
from tests/seed.sql. Set QUARRY_TEST_DB_URL to override the URL. SQLite browser
tests run standalone with no external database.
"""

from __future__ import annotations

from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import sqlite3
import subprocess
import time
import urllib.error
import urllib.request

import pytest

REPO = Path(__file__).resolve().parent.parent

TEST_DB_URL = os.environ.get(
    "QUARRY_TEST_DB_URL", "postgresql://localhost:5432/quarry_test"
)


# ---------------------------------------------------------------------------
# environment probes (each returns bool; used to skip, never to fail)
# ---------------------------------------------------------------------------

def _psql() -> str | None:
    for cand in ("psql", "/opt/homebrew/opt/postgresql@13/bin/psql"):
        if shutil.which(cand) or Path(cand).exists():
            return cand
    return None


def _db_reachable() -> bool:
    psql = _psql()
    if not psql:
        return False
    try:
        proc = subprocess.run(
            [psql, TEST_DB_URL, "-tAc", "SELECT 1"],
            capture_output=True, text=True, timeout=8,
        )
        return proc.returncode == 0 and proc.stdout.strip() == "1"
    except Exception:
        return False


def _redis_reachable() -> bool:
    cli = shutil.which("redis-cli") or shutil.which("/opt/homebrew/bin/redis-cli")
    if not cli:
        return False
    try:
        target = os.environ.get("QUARRY_TEST_REDIS_URL")
        args = [cli, "-u", target, "ping"] if target else [cli, "ping"]
        proc = subprocess.run(args, capture_output=True, text=True, timeout=5)
        return proc.returncode == 0 and "PONG" in proc.stdout.upper()
    except Exception:
        return False


def _docker_reachable() -> bool:
    if not shutil.which("docker"):
        return False
    try:
        proc = subprocess.run(
            ["docker", "version", "--format", "{{.Server.Version}}"],
            capture_output=True, text=True, timeout=10,
        )
        return proc.returncode == 0
    except Exception:
        return False


def _rust_binary() -> str:
    explicit = os.environ.get("QUARRY_RUST_BINARY")
    if explicit:
        return explicit
    for candidate in (REPO / "target/debug/qy", REPO / "target/release/qy"):
        if candidate.is_file():
            return str(candidate)
    raise pytest.UsageError(
        "Missing native qy binary — run 'cargo build --locked --bin qy' or set QUARRY_RUST_BINARY."
    )


DB_OK = _db_reachable()
REDIS_OK = _redis_reachable()
DOCKER_OK = _docker_reachable()

requires_db = pytest.mark.skipif(not DB_OK, reason="quarry_test Postgres not reachable")
requires_redis = pytest.mark.skipif(not REDIS_OK, reason="local redis-cli/redis not reachable")
requires_docker = pytest.mark.skipif(not DOCKER_OK, reason="docker binary/daemon not available")


def pytest_configure(config: pytest.Config) -> None:
    for name, desc in (
        ("unit", "pure logic; no DB, network, or subprocess"),
        ("integration", "in-process or API checks against a real database engine"),
        ("e2e", "drives a real qy CLI / GUI server subprocess"),
        ("browser", "drives the real GUI frontend in a headless browser (Playwright)"),
    ):
        config.addinivalue_line("markers", f"{name}: {desc}")


_BROWSER_FIXTURES = {"page", "page_sqlite", "page_sqlite_default_language", "page_sqlite_workspaces", "gui_url", "_pw_browser"}
_INTEGRATION_FIXTURES = {"pg_exec", "gui_server", "sqlite_gui_server"}


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        fx = set(getattr(item, "fixturenames", []))
        if fx & _BROWSER_FIXTURES and not item.get_closest_marker("browser"):
            item.add_marker(pytest.mark.browser)
        if any(item.get_closest_marker(m) for m in ("unit", "integration", "e2e")):
            continue
        if fx & _BROWSER_FIXTURES:
            item.add_marker(pytest.mark.e2e)
        elif fx & _INTEGRATION_FIXTURES:
            item.add_marker(pytest.mark.integration)
        else:
            item.add_marker(pytest.mark.unit)


def pytest_report_header(config: pytest.Config) -> list[str]:
    def dot(ok: bool) -> str:
        return "available" if ok else "MISSING (dependent tests skip)"
    return [
        "quarry test environment:",
        f"  postgres ({TEST_DB_URL}): {dot(DB_OK)}",
        f"  redis:                    {dot(REDIS_OK)}",
        f"  browser (playwright):     {dot(BROWSER_OK)}",
        f"  docker:                   {dot(DOCKER_OK)}",
    ]


@pytest.fixture(autouse=True)
def _isolated_runtime_state(tmp_path: Path, monkeypatch):
    """Isolate cache, tunnel registry, and assistant history per test."""
    monkeypatch.setenv("QUARRY_CACHE_FILE", str(tmp_path / "gui-cache.json"))
    monkeypatch.setenv("QUARRY_TUNNEL_REGISTRY_FILE", str(tmp_path / "tunnels.json"))
    monkeypatch.setenv("QUARRY_AI_HOME", str(tmp_path / "assistant"))


# ---------------------------------------------------------------------------
# workspace helpers
# ---------------------------------------------------------------------------

def _write_ws(dirpath: Path) -> Path:
    (dirpath / "connections.toml").write_text(
        f'[testpg]\nurl = "{TEST_DB_URL}"\nengine = "postgres"\nenv = "test"\n',
        encoding="utf-8",
    )
    (dirpath / "queries").mkdir(exist_ok=True)
    return dirpath


@pytest.fixture()
def pg_exec():
    """Run raw SQL against the test Postgres via psql for test setup/teardown."""
    def run(sql: str):
        psql = _psql()
        assert psql, "psql is required for Postgres fixtures"
        proc = subprocess.run(
            [psql, TEST_DB_URL, "-v", "ON_ERROR_STOP=1", "-c", sql],
            capture_output=True, text=True, timeout=15,
        )
        return proc.returncode, proc.stdout, proc.stderr
    return run


# ---------------------------------------------------------------------------
# GUI server fixture (native Rust `qy gui` process on an ephemeral port)
# ---------------------------------------------------------------------------

class GuiClient:
    def __init__(self, base: str):
        self.base = base

    def _req(self, method: str, path: str, body=None, headers=None):
        data = json.dumps(body).encode() if body is not None else None
        h = {"Content-Type": "application/json"} if data else {}
        h.update(headers or {})
        req = urllib.request.Request(self.base + path, data=data, headers=h, method=method)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=30) as r:
                return r.status, json.loads(r.read().decode() or "null")
        except urllib.error.HTTPError as e:
            raw = e.read().decode()
            try:
                return e.code, json.loads(raw)
            except json.JSONDecodeError:
                return e.code, raw

    def get(self, path: str, headers=None):
        return self._req("GET", path, None, headers)

    def post(self, path: str, body: dict, headers=None):
        return self._req("POST", path, body, headers)


@contextmanager
def _running_gui(tmp_path: Path, seed_queries=None, extra_conn: str | None = None,
                 connections_toml: str | None = None, registered_workspaces=None,
                 federated_launch: bool = False):
    """Start the native Rust GUI HTTP server on an ephemeral port against a temp workspace."""
    _write_ws(tmp_path)
    if connections_toml is not None:
        (tmp_path / "connections.toml").write_text(connections_toml, encoding="utf-8")
    if extra_conn:
        with (tmp_path / "connections.toml").open("a", encoding="utf-8") as f:
            f.write(extra_conn)
    for name, text in (seed_queries or {}).items():
        (tmp_path / "queries" / f"{name}.sql").write_text(text, encoding="utf-8")
    if _psql() and _psql() != "psql":
        os.environ["QUARRY_PSQL"] = _psql()

    rust_binary = _rust_binary()
    config = tmp_path / "config.toml"
    if registered_workspaces is not None:
        config.write_text("workspaces = " + json.dumps([str(p) for p in registered_workspaces]), encoding="utf-8")
    elif not config.exists():
        config.write_text("", encoding="utf-8")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        rust_port = sock.getsockname()[1]
    env = dict(os.environ, QUARRY_CONFIG=str(config), QUARRY_UPDATE_CHECK="0")
    log = (tmp_path / "rust-http.log").open("wb")
    args = [rust_binary, "--config", str(config)]
    if registered_workspaces is None:
        args += ["--workspace", str(tmp_path)]
    process = subprocess.Popen([*args, "gui", "--port", str(rust_port), "--no-browser"], env=env, stdout=log, stderr=log)
    base = f"http://127.0.0.1:{rust_port}"
    readiness_path = "/quarry/" if federated_launch else "/api/version"
    try:
        for _ in range(100):
            if process.poll() is not None:
                raise RuntimeError("Rust GUI exited: " + (tmp_path / "rust-http.log").read_text())
            try:
                with urllib.request.urlopen(base + readiness_path, timeout=1) as response:
                    if response.status == 200:
                        break
            except OSError:
                time.sleep(0.05)
        else:
            raise RuntimeError("Rust GUI startup timed out")
        if federated_launch:
            launch_url = next(
                line.removeprefix("Quarry GUI → ")
                for line in (tmp_path / "rust-http.log").read_text().splitlines()
                if line.startswith("Quarry GUI → ")
            )
            assert "#quarry_workbench=" in launch_url
            yield launch_url
        else:
            yield base
    finally:
        process.send_signal(signal.SIGINT)
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
        log.close()


@pytest.fixture()
def gui_server(tmp_path: Path):
    with _running_gui(tmp_path) as base:
        yield GuiClient(base)


@pytest.fixture()
def gui_url(tmp_path: Path):
    with _running_gui(tmp_path) as base:
        yield base


@pytest.fixture()
def sqlite_gui_url(tmp_path: Path):
    """Real SQLite files and GUI; no Postgres, Docker, or external database."""
    configs = []
    for env in ("dev", "local", "prod"):
        path = tmp_path / f"notes-{env}.db"
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript('''
                CREATE TABLE entries (id INTEGER PRIMARY KEY, note TEXT NOT NULL);
                CREATE VIEW recent_entries AS SELECT * FROM entries WHERE id > 248;
                CREATE TABLE "order" (id INTEGER PRIMARY KEY, note TEXT);
                CREATE TABLE "daily.events" (id INTEGER PRIMARY KEY, note TEXT);
            ''')
            db.executemany("INSERT INTO entries VALUES (?, ?)",
                           [(i, f"{env} note {i}") for i in range(1, 251)])
            db.execute('INSERT INTO "order" VALUES (1, ?)', (f"{env} reserved",))
            db.execute('INSERT INTO "daily.events" VALUES (1, ?)', (f"{env} dotted",))
            db.execute('CREATE TABLE wide_columns (' + ', '.join(
                f'field_{i} INTEGER' for i in range(125)) + ')')
        configs.append(
            f'[notes_{env}]\nurl = "sqlite:///notes-{env}.db"\nengine = "sqlite"\n'
            f'env = "{env}"\ndb = "notes"\ngroup = "files"\n'
            f'production = {str(env == "prod").lower()}\n')
    configs.append('[archive]\nurl = "sqlite:///notes-dev.db"\nengine = "sqlite"\n'
                   'env = "dev"\ngroup = "files"\n')
    with _running_gui(tmp_path, connections_toml="\n".join(configs)) as base:
        yield base


@pytest.fixture()
def sqlite_gui_server(sqlite_gui_url):
    yield GuiClient(sqlite_gui_url)


# ---------------------------------------------------------------------------
# Playwright browser fixtures
# ---------------------------------------------------------------------------

def _playwright_ready() -> bool:
    try:
        import playwright  # noqa: F401
    except Exception:
        return False
    cache = Path.home() / "Library" / "Caches" / "ms-playwright"
    alt = Path.home() / ".cache" / "ms-playwright"
    return any(p.exists() and any(p.glob("chromium*")) for p in (cache, alt))


BROWSER_OK = _playwright_ready()
requires_chromium = pytest.mark.skipif(not BROWSER_OK, reason="playwright+chromium unavailable")
requires_browser = pytest.mark.skipif(
    not (BROWSER_OK and DB_OK), reason="playwright+chromium or test DB unavailable")


def _assert_web_dist_fresh() -> None:
    """Fail fast when uncommitted web/src edits haven't been rebuilt into web/dist."""
    index = REPO / "web" / "dist" / "index.html"
    if not index.is_file():
        raise pytest.UsageError("Missing web/dist/index.html — run 'cd web && npm run build' before pytest.")
    try:
        dirty = subprocess.check_output(
            ["git", "status", "--porcelain", "--", "web/src"],
            cwd=REPO, text=True, stderr=subprocess.DEVNULL, timeout=5,
        ).splitlines()
    except Exception:
        return
    dist_mtime = index.stat().st_mtime
    stale = []
    for line in dirty:
        rel = line[3:].strip().split(" -> ")[-1]
        candidate = REPO / rel
        if candidate.is_file() and ".test." not in candidate.name and candidate.stat().st_mtime > dist_mtime + 1.0:
            stale.append(rel)
    if stale:
        raise pytest.UsageError(
            "Built workbench bundle is stale relative to modified web/src files "
            f"({', '.join(stale[:5])}) — run 'cd web && npm run build' before pytest."
        )


@pytest.fixture(scope="session")
def _pw_browser():
    _assert_web_dist_fresh()
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        browser = p.chromium.launch()
        yield browser
        browser.close()


def stub_cdn(ctx) -> None:
    ctx.route("**://cdn.jsdelivr.net/**",
              lambda route: route.fulfill(status=200, content_type="text/css", body=""))


def stub_events(ctx) -> None:
    ctx.route("**/api/events",
              lambda route: route.fulfill(status=200, content_type="text/event-stream",
                                          body="retry: 86400000\n\n"))


def english_browser_context(browser, **options):
    ctx = browser.new_context(**options)
    ctx.add_init_script("if (localStorage.getItem('qy_lang') === null) localStorage.setItem('qy_lang', 'en');")
    return ctx


@pytest.fixture()
def page(_pw_browser, gui_url):
    ctx = english_browser_context(_pw_browser, viewport={"width": 1280, "height": 900})
    stub_cdn(ctx)
    stub_events(ctx)
    pg = ctx.new_page()
    pg._console_errors = []
    pg.on("console", lambda m: m.type == "error" and pg._console_errors.append(m.text))
    pg.on("pageerror", lambda e: pg._console_errors.append(str(e)))
    pg.goto(gui_url, wait_until="networkidle")
    try:
        yield pg
    finally:
        ctx.close()


@pytest.fixture()
def page_sqlite(_pw_browser, sqlite_gui_url):
    ctx = english_browser_context(_pw_browser, viewport={"width": 1280, "height": 900})
    stub_cdn(ctx)
    stub_events(ctx)
    pg = ctx.new_page()
    pg._console_errors = []
    pg.on("console", lambda m: m.type == "error" and pg._console_errors.append(m.text))
    pg.on("pageerror", lambda e: pg._console_errors.append(str(e)))
    pg.goto(sqlite_gui_url, wait_until="networkidle")
    try:
        yield pg
    finally:
        ctx.close()


@pytest.fixture()
def page_sqlite_default_language(_pw_browser, sqlite_gui_url):
    ctx = _pw_browser.new_context(viewport={"width": 1280, "height": 900})
    stub_cdn(ctx)
    stub_events(ctx)
    pg = ctx.new_page()
    pg._console_errors = []
    pg.on("console", lambda m: m.type == "error" and pg._console_errors.append(m.text))
    pg.on("pageerror", lambda e: pg._console_errors.append(str(e)))
    pg.goto(sqlite_gui_url, wait_until="networkidle")
    try:
        yield pg
    finally:
        ctx.close()


@pytest.fixture()
def page_sqlite_workspaces(_pw_browser, tmp_path: Path, monkeypatch):
    monkeypatch.setenv("QUARRY_CONFIG", str(tmp_path / "isolated-config.toml"))
    homes = []
    for name in ("brain", "yiminlab"):
        home = tmp_path / name
        (home / "data").mkdir(parents=True)
        (home / "queries").mkdir()
        with closing(sqlite3.connect(home / "data" / "local.db")) as db, db:
            db.execute('CREATE TABLE records (id INTEGER PRIMARY KEY, owner TEXT, note TEXT)')
            db.execute('INSERT INTO records VALUES (1, ?, ?)', (name, f'{name} own data'))
        (home / "connections.toml").write_text(
            f'[{name}_local]\nurl = "sqlite:///data/local.db"\nengine = "sqlite"\n'
            f'db = "{name}_notes"\nenv = "local"\ngroup = "{name}"\n', encoding="utf-8")
        homes.append(str(home))
    with _running_gui(tmp_path, connections_toml="", registered_workspaces=homes) as url:
        ctx = english_browser_context(_pw_browser, viewport={"width": 1280, "height": 900})
        stub_cdn(ctx)
        stub_events(ctx)
        pg = ctx.new_page()
        pg._console_errors = []
        pg.on("console", lambda m: m.type == "error" and pg._console_errors.append(m.text))
        pg.on("pageerror", lambda e: pg._console_errors.append(str(e)))
        pg.goto(url, wait_until="networkidle")
        try:
            yield pg
        finally:
            ctx.close()
