"""Browser e2e for the GUI feature matrix (TESTING.md "GUI feature matrix").

Covers the rows the original test_gui_browser.py left open: draft preservation,
env-set pills / prod guard, request-race latest-wins, numeric sort + restore,
persistence across reloads, redis key tree, and assorted grid/toolbar gaps.

Console errors are an autouse invariant here: any page-level JS error fails the
test that produced it.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

import pytest

from conftest import _running_gui, requires_chromium, stub_cdn, stub_events, english_browser_context, DB_OK, REDIS_OK, TEST_DB_URL
from test_gui_browser import _run_result, _select_testpg, _set_sql
from test_gui_browser import page_saved  # noqa: F401  (fixture reused below)

pytestmark = [requires_chromium, pytest.mark.browser]


def test_header_project_links_open_in_new_tabs(page_sqlite):
    page = page_sqlite
    workbench = page.url
    homepage = "https://yiminspace.github.io/quarry/"
    repository = "https://github.com/yiminspace/quarry"
    page.context.route(f"{homepage}**", lambda route: route.fulfill(body="Quarry homepage"))
    page.context.route(repository, lambda route: route.fulfill(body="Quarry repository"))

    brand = page.get_by_role("link", name="Quarry", exact=True)
    github = page.locator(".vg-topbar").get_by_role("link", name="GitHub", exact=True)
    assert page.locator(".vg-topbar > .vg-switcher + .vg-topbar-github").count() == 1
    assert github.get_attribute("title") == "GitHub"

    for control, url in ((brand.locator(".logo"), homepage),
                         (brand.locator(".brand"), homepage), (github, repository)):
        with page.expect_popup() as popup:
            control.click()
        with_popup = popup.value
        with_popup.wait_for_url(url)
        assert with_popup.evaluate("window.opener === null")
        with_popup.close()
        assert page.url == workbench

    with page.expect_navigation():
        page.locator(".vg-lang-switch").click()
    with page.expect_popup() as popup:
        brand.press("Enter")
    popup.value.wait_for_url(f"{homepage}zh.html")
    popup.value.close()
    assert page.url == workbench


@pytest.mark.parametrize(
    "label,theme,style,tone,dark_background,light_background",
    [
        ("Trace Paper", "trace", "classic", "quiet", "rgb(14, 28, 48)", "rgb(242, 241, 232)"),
        ("Exam Hall", "examhall", "plain", "crisp", "rgb(0, 0, 0)", "rgb(255, 255, 255)"),
        ("IELTS Lab", "ielts", "plain", "crisp", "rgb(0, 0, 0)", "rgb(255, 255, 255)"),
    ],
)
def test_voyage_theme_presets_apply_and_persist(
    page_sqlite, label, theme, style, tone, dark_background, light_background
):
    page = page_sqlite
    palette = page.locator(".vg-switcher-trigger")
    card = page.get_by_role("menuitemradio", name=label, exact=True)

    def appearance():
        return page.evaluate("""() => {
            const { theme, mode, style, tone } = document.documentElement.dataset;
            return [theme, mode, style, tone, getComputedStyle(document.body).backgroundColor];
        }""")

    palette.click()
    card.click()
    assert appearance() == [theme, "dark", style, tone, dark_background]

    page.locator(".vg-switcher-mode").click()
    assert appearance() == [theme, "light", style, tone, light_background]
    page.reload()
    palette.wait_for()
    assert appearance() == [theme, "light", style, tone, light_background]
    palette.click()
    assert card.get_attribute("aria-checked") == "true"


def test_table_query_disclosure_preserves_draft_and_does_not_execute(page_noparam):
    page = page_noparam
    _select_testpg(page)
    _set_sql(page, "select 42 as keep_my_draft")
    requests = []
    page.on("request", lambda req: requests.append(req.url) if req.method == "POST" and
            (req.url.endswith("/api/query") or req.url.endswith("/api/run")) else None)
    row = page.locator('.table-query-group').filter(has=page.locator('[data-t="customers"]'))
    row.locator('[data-t="customers"]').click()
    _run_result(page)
    requests.clear()
    row.locator('[data-q="all-cust"]').click()
    page.wait_for_function("document.querySelector('#sql').value.includes('FROM customers')")
    assert not requests
    assert page.evaluate("JSON.parse(localStorage.qy_tabs).some(t => t.sql === 'select 42 as keep_my_draft')")
    assert page.locator('.query-count').count() == 0
    assert page.locator('#sql').get_attribute('readonly') is not None
    assert page.locator('#sql').evaluate('el => getComputedStyle(el).cursor') == 'not-allowed'
    assert 'read-only' in page.locator('#sql').get_attribute('title')
    fixed_index = page.locator('#tabs [aria-selected="true"]').get_attribute('data-i')
    tab_count = page.evaluate('JSON.parse(localStorage.qy_tabs).length')
    row.locator('[data-q="all-cust"]').click()
    assert page.evaluate('JSON.parse(localStorage.qy_tabs).length') == tab_count
    assert not requests
    original = page.locator('#sql').input_value()
    page.locator('#copySavedBtn').click()
    assert page.locator('#sql').get_attribute('readonly') is None
    _set_sql(page, 'select 123 as editable_copy')
    assert row.locator('[data-q="all-cust"]').get_attribute('aria-pressed') == 'false'
    page.locator('#tabs [data-i="' + fixed_index + '"]').click()
    assert row.locator('[data-q="all-cust"]').get_attribute('aria-pressed') == 'true'
    row.locator('[data-q="all-cust"]').click()
    assert page.locator('#sql').input_value() == original
    assert row.locator('[data-q="all-cust"]').get_attribute('aria-pressed') == 'true'
    page.get_by_role('button', name='Collapse all', exact=True).click()
    assert page.locator('#sql').input_value() == original
    assert not row.is_visible()


def test_fixed_query_uses_explicit_environment_without_production_autorun(page_envset):
    page = page_envset
    page.route('**/api/queries', lambda route: route.fulfill(json=[dict(
        name='prod-customers', queryId='pinned-prod', db='shop_prod', desc='Production customers',
        sql='SELECT * FROM customers', params=[])]))
    page.reload(wait_until='networkidle')
    requests = []
    page.on('request', lambda req: requests.append(req.url) if req.method == 'POST' and
            (req.url.endswith('/api/query') or req.url.endswith('/api/run')) else None)
    # The workspace index remains available even before a connection is selected.
    page.locator('.qname[data-q="prod-customers"]').click()
    page.locator('#prodBadge').wait_for(state='visible')
    count = page.evaluate('JSON.parse(localStorage.qy_tabs).length')
    page.locator('.qname[data-q="prod-customers"]').last.click()
    assert page.evaluate('JSON.parse(localStorage.qy_tabs).length') == count
    assert page.locator('#sql').get_attribute('readonly') is not None
    assert not requests


def test_saved_query_waits_for_tables_before_anchoring(page_noparam):
    page = page_noparam
    pending = []
    page.route('**/api/tables?*', lambda route: pending.append(route))
    page.locator('.query-index-children [data-q="all-cust"]').click()
    page.wait_for_timeout(100)
    assert page.locator('.other-queries').count() == 0
    assert pending
    for route in pending:
        route.fulfill(json={'engine': 'postgres', 'tables': ['public.customers'], 'capped': False})
    query = page.locator('#tbl-panel [data-q="all-cust"]')
    query.wait_for(state='visible')
    assert query.get_attribute('aria-pressed') == 'true'
    assert page.locator('#tbl-panel [data-t="public.customers"]').get_attribute('aria-expanded') == 'true'
    assert page.locator('.other-queries').count() == 0


@pytest.mark.parametrize('direction', ['ArrowUp', 'ArrowDown'])
def test_fixed_query_history_shortcuts_restore_editable_tab(page_noparam, direction):
    page = page_noparam
    _select_testpg(page)
    history_sql = 'select 7 as previous_query'
    draft_sql = 'select 88 as unfinished_draft'
    _run_sql(page, history_sql)
    if direction == 'ArrowDown':
        _set_sql(page, draft_sql)
        page.locator('#sql').press('ControlOrMeta+ArrowUp')
        assert page.locator('#sql').input_value() == history_sql
    page.locator('.query-index-children [data-q="all-cust"]').click()
    page.wait_for_selector('#grid table tbody tr')
    template = page.locator('#sql').input_value()
    assert page.locator('#sql').get_attribute('readonly') is not None
    requests = []
    page.on('request', lambda req: requests.append(req.url) if req.method == 'POST' else None)
    page.locator('#sql').press('ControlOrMeta+' + direction)
    assert page.locator('#sql').input_value() == (draft_sql if direction == 'ArrowDown' else history_sql)
    assert page.locator('#sql').get_attribute('readonly') is None
    assert page.evaluate('JSON.parse(localStorage.qy_tabs).find(tab => tab.savedQueryId).sql') == template
    assert not requests


def test_graph_query_discovery_rows(page_neptune):
    page = page_neptune
    queries = [
        {'name': 'related', 'db': 'graph', 'desc': '查看记忆关联',
         'sql': 'MATCH (n:MindNode)-[r]->(a:Artifact) RETURN n LIMIT 10', 'params': []},
        {'name': 'structure', 'db': 'graph', 'desc': '查看节点类别',
         'sql': 'MATCH (n) RETURN labels(n) LIMIT 10', 'params': []},
    ]
    page.route('**/api/queries', lambda route: route.fulfill(json=queries))
    page.route('**/api/tables?*', lambda route: route.fulfill(json={
        'engine': 'neptune', 'tables': [], 'capped': False}))
    page.route('**/api/query', lambda route: route.fulfill(json={
        'columns': [], 'rows': [], 'rowCount': 0, 'truncated': False,
        'elapsedMs': 0, 'engine': 'neptune', 'sql': '', 'downloadBytes': 0}))
    page.reload(wait_until='networkidle')
    page.locator('.dbrow[data-db="graph"]').click()
    page.locator('#tbl-panel [data-t="MindNode"]').wait_for()
    assert page.locator('.query-count').count() == 0
    for label in ('MindNode', 'Artifact'):
        row = page.locator('.table-query-group').filter(has=page.locator('[data-t="' + label + '"]'))
        row.locator('[data-t="' + label + '"]').click()
        assert row.locator('[data-q="related"]').inner_text() == '查看记忆关联'
    assert page.locator('.other-queries').count() == 0
    assert page.locator('.query-index-children [data-q="structure"]').is_visible()


def test_query_titles_expand_description_without_counts(page_envset, tmp_path):
    page = page_envset
    description = 'LINE 相关记忆，按更新时间倒序返回 10 条，每条摘要最多 500 字符。'
    queries = [dict(name='line', db='testpg', desc=description,
                    sql='SELECT * FROM customers', params=[]),
               dict(name='shop-query', db='shop', desc='查看客户记录',
                    sql='SELECT * FROM customers', params=[])]
    page.route('**/api/queries', lambda route: route.fulfill(json=queries))
    page.reload(wait_until='networkidle')
    _select_testpg(page)
    assert page.locator('.query-count').count() == 0
    heading = page.locator('[data-saved-ws]').first
    assert 'All queries' in heading.inner_text()
    assert 'vg-grp' not in (heading.get_attribute('class') or '')
    row = page.locator('.table-query-group').filter(has=page.locator('[data-t="customers"]'))
    row.locator('[data-t="customers"]').click()
    query = row.locator('[data-q="line"]')
    assert query.locator('.query-title').inner_text() == 'LINE 相关记忆'
    assert query.locator('.query-description').count() == 0
    query.click()
    assert query.locator('.query-description').inner_text() == description
    assert query.get_attribute('aria-pressed') == 'true'
    assert query.locator('.query-description').evaluate('el => el.scrollWidth <= el.clientWidth')
    page.screenshot(path=str(tmp_path / 'sidebar-layout.png'))
    print('Layout screenshot:', tmp_path / 'sidebar-layout.png')


def test_app_uses_distinct_svg_favicon(page):
    icon = page.locator('head link[rel="icon"]')
    assert icon.get_attribute("type") == "image/svg+xml"
    assert icon.get_attribute("href") == "/quarry/favicon.svg"
    response = page.request.get(icon.evaluate("node => node.href"))
    assert response.ok
    favicon_svg = response.text()
    assert "<text" not in favicon_svg
    brand_svg = page.locator(".vg-logo svg.brand-mark")
    assert brand_svg.count() == 1
    assert brand_svg.locator("path").count() >= 2


# ---------------------------------------------------------------------------
# helpers + fixtures
# ---------------------------------------------------------------------------

def _mk_page(browser, url):
    ctx = english_browser_context(browser, viewport={"width": 1280, "height": 900})
    stub_cdn(ctx)
    stub_events(ctx)
    pg = ctx.new_page()
    pg._console_errors = []
    pg.on("console", lambda m: m.type == "error" and pg._console_errors.append(m.text))
    pg.on("pageerror", lambda e: pg._console_errors.append(str(e)))
    pg.goto(url, wait_until="networkidle")
    return ctx, pg


@pytest.fixture(autouse=True)
def _console_clean(request):
    """Invariant: no page JS errors during any test in this module."""
    # Keep the legacy Postgres requirement, but do not gate SQLite's standalone
    # browser coverage on a server it never connects to.
    if not {"page_sqlite", "page_sqlite_workspaces", "page_sqlite_default_language", "page_registered_providers"}.intersection(request.fixturenames) and not DB_OK:
        pytest.skip("quarry_test Postgres not reachable")
    pages = [request.getfixturevalue(n)
             for n in ("page", "page_envset", "page_envset_local", "page_noparam",
                       "page_redis", "page_redis_capped", "page_dead", "page_clip",
                       "page_explicit_production", "page_saved", "page_missing_group", "page_neptune", "page_saved_multi", "page_sqlite", "page_sqlite_workspaces", "page_sqlite_default_language", "page_registered_providers")
             if n in request.fixturenames]     # grab refs while fixtures are alive
    yield
    for pg in pages:
        # network-layer noise (offline CDN icons, deliberately aborted requests)
        # is not a page JS error — only real script errors fail the test
        errors = [e for e in pg._console_errors
                  if "Failed to load resource" not in e and "net::ERR_" not in e]
        assert not errors, f"console errors: {errors}"


ENVSET_TOML = f"""
[shop_dev]
url = "{TEST_DB_URL}"
engine = "postgres"
env = "dev"
db = "shop"
group = "acme"

[shop_prod]
url = "{TEST_DB_URL}"
engine = "postgres"
env = "prod"
production = true
db = "shop"
group = "acme"
"""

NEPTUNE_ENVSET_TOML = """
[graph_dev]
url = "https://dev.example.neptune.amazonaws.com:8182"
engine = "neptune"
env = "dev"
db = "graph"
group = "brain"

[graph_local]
url = "https://localhost:18182"
engine = "neptune"
env = "local"
db = "graph"
group = "brain"

[graph_prod]
url = "https://prod.example.neptune.amazonaws.com:8182"
engine = "neptune"
env = "prod"
production = true
db = "graph"
group = "brain"
"""


@pytest.fixture()
def page_neptune(_pw_browser, tmp_path):
    with _running_gui(tmp_path, extra_conn=NEPTUNE_ENVSET_TOML) as url:
        ctx, pg = _mk_page(_pw_browser, url)
        try:
            yield pg
        finally:
            ctx.close()


@pytest.fixture()
def page_envset(_pw_browser, tmp_path):
    """A page whose workspace adds a two-env set (shop: dev + prod) on the test DB."""
    with _running_gui(tmp_path, extra_conn=ENVSET_TOML) as url:
        ctx, pg = _mk_page(_pw_browser, url)
        try:
            yield pg
        finally:
            ctx.close()


ENVSET_LOCAL_TOML = f"""
[stash_prod]
url = "{TEST_DB_URL}"
engine = "postgres"
env = "prod"
production = true
db = "stash"
group = "acme"

[stash_local]
url = "{TEST_DB_URL}"
engine = "postgres"
env = "local"
db = "stash"
group = "acme"
"""


@pytest.fixture()
def page_envset_local(_pw_browser, tmp_path):
    """A page whose workspace adds a two-env set (stash: prod registered *before*
    local, no dev) — exercises "local always sorts first" (issue #44)."""
    with _running_gui(tmp_path, extra_conn=ENVSET_LOCAL_TOML) as url:
        ctx, pg = _mk_page(_pw_browser, url)
        try:
            yield pg
        finally:
            ctx.close()


MISSING_GROUP_ENVSET_TOML = f"""
[queue_local]
url = "redis://127.0.0.1:6379/0"
engine = "redis"
env = "local"
db = "queue"
group = "acme"

[queue]
url = "redis://dev.example.com:6379/0"
engine = "redis"
env = "dev"
"""


@pytest.fixture()
def page_missing_group(_pw_browser, tmp_path):
    """One env sibling omits group; the sidebar must still render one env-set."""
    with _running_gui(tmp_path, extra_conn=MISSING_GROUP_ENVSET_TOML) as url:
        ctx, pg = _mk_page(_pw_browser, url)
        try:
            yield pg
        finally:
            ctx.close()


@pytest.fixture()
def page_noparam(_pw_browser, tmp_path):
    """A page whose workspace seeds a saved query WITHOUT params (runs on click)."""
    q = "-- @name: all-cust\n-- @db: testpg\nSELECT * FROM customers ORDER BY id\n"
    with _running_gui(tmp_path, seed_queries={"all-cust": q}) as url:
        ctx, pg = _mk_page(_pw_browser, url)
        try:
            yield pg
        finally:
            ctx.close()


@pytest.fixture()
def page_saved_multi(_pw_browser, tmp_path):
    """A page with a shop env-set AND a saved query bound to testpg — lets us run a
    saved query while the active tab is bound to a DIFFERENT connection."""
    q = "-- @name: all-cust\n-- @db: testpg\nSELECT * FROM customers ORDER BY id\n"
    with _running_gui(tmp_path, extra_conn=ENVSET_TOML,
                      seed_queries={"all-cust": q}) as url:
        ctx, pg = _mk_page(_pw_browser, url)
        try:
            yield pg
        finally:
            ctx.close()


# --- redis: reuse a local redis on 6379 (CI service) or spawn an ephemeral one ---

_REDIS_SERVER = shutil.which("redis-server") or (
    "/opt/homebrew/bin/redis-server"
    if shutil.which("/opt/homebrew/bin/redis-server") else None)
_REDIS_KEYS = ["qygui:sess:1", "qygui:sess:2", "qygui:jobs"]


def _rcli(url: str, *args: str) -> str:
    cli = shutil.which("redis-cli") or "/opt/homebrew/bin/redis-cli"
    r = subprocess.run([cli, "-u", url, *args], capture_output=True, text=True, timeout=10)
    return r.stdout.strip()


@contextmanager
def _redis_running():
    """Yield a usable redis URL: the shared local redis (db 15) when reachable,
    else an ephemeral redis-server on a free port; skips when neither exists."""
    if REDIS_OK:
        from urllib.parse import urlsplit, urlunsplit
        target = urlsplit(os.environ.get("QUARRY_TEST_REDIS_URL", "redis://127.0.0.1:6379"))
        yield urlunsplit(target._replace(path="/15"))
        return
    if not (_REDIS_SERVER and (shutil.which("redis-cli") or shutil.which("/opt/homebrew/bin/redis-cli"))):
        pytest.skip("no redis reachable and no redis-server binary")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    proc = subprocess.Popen(
        [_REDIS_SERVER, "--port", str(port), "--save", "", "--appendonly", "no"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    rurl = f"redis://127.0.0.1:{port}/0"
    try:
        for _ in range(50):  # wait for readiness
            if _rcli(rurl, "ping") == "PONG":
                break
            time.sleep(0.1)
        else:
            pytest.skip("ephemeral redis-server did not come up")
        yield rurl
    finally:
        proc.terminate()


@contextmanager
def _redis_page(browser, tmp_path, rurl):
    extra = f'[testredis]\nurl = "{rurl}"\nengine = "redis"\n'
    with _running_gui(tmp_path, extra_conn=extra) as url:
        ctx, pg = _mk_page(browser, url)
        try:
            yield pg
        finally:
            ctx.close()


@pytest.fixture()
def page_redis(_pw_browser, tmp_path):
    """A page whose workspace adds a redis connection with a small seeded key tree."""
    with _redis_running() as rurl:
        _rcli(rurl, "del", *_REDIS_KEYS)
        _rcli(rurl, "set", "qygui:sess:1", "alpha", "EX", "3600")
        _rcli(rurl, "set", "qygui:sess:2", "beta")
        _rcli(rurl, "rpush", "qygui:jobs", "a", "b")
        try:
            with _redis_page(_pw_browser, tmp_path, rurl) as pg:
                yield pg
        finally:
            _rcli(rurl, "del", *_REDIS_KEYS)


@pytest.fixture()
def page_redis_capped(_pw_browser, tmp_path):
    """A page whose redis connection holds >400 keys, so the key list is capped."""
    with _redis_running() as rurl:
        keys = [f"qycap:{i}" for i in range(401)]
        _rcli(rurl, "mset", *[a for k in keys for a in (k, "x")])
        try:
            with _redis_page(_pw_browser, tmp_path, rurl) as pg:
                yield pg
        finally:
            _rcli(rurl, "del", *keys)


DEAD_TOML = '[deadpg]\nurl = "postgresql://127.0.0.1:9/nope"\nengine = "postgres"\n'


@pytest.fixture()
def page_dead(_pw_browser, tmp_path):
    """A page whose workspace adds an unreachable postgres connection."""
    with _running_gui(tmp_path, extra_conn=DEAD_TOML) as url:
        ctx, pg = _mk_page(_pw_browser, url)
        try:
            yield pg
        finally:
            ctx.close()


@pytest.fixture()
def page_clip(_pw_browser, gui_url):
    """A page with clipboard permissions granted (for copy-path tests)."""
    ctx = english_browser_context(_pw_browser, viewport={"width": 1280, "height": 900})
    ctx.grant_permissions(["clipboard-read", "clipboard-write"])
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


def _col_values(page, nth: int = 2) -> list[str]:
    """Text of the nth cell (1-based; 1 = rownum) of every body row."""
    return page.evaluate(
        f"[...document.querySelectorAll('#grid tbody tr td:nth-child({nth})')]"
        ".map(td => td.textContent)")


def _run_sql(page, sql: str):
    _set_sql(page, sql)
    page.locator("#runBtn").click()
    _run_result(page)


# ---------------------------------------------------------------------------
# 1. Draft preservation (fix: table click / history recall must not lose SQL)
# ---------------------------------------------------------------------------

def test_table_click_preserves_draft_on_previous_tab(page):
    _select_testpg(page)
    _set_sql(page, "select 123 as draft_marker")     # hand-written, never run
    page.locator('#tbl-panel .tname[data-t="customers"]').click()
    page.wait_for_selector("#grid table tbody tr")
    assert page.locator(".tab[data-i]").count() == 2
    assert page.locator("#sql").input_value() == "select * from customers"
    page.locator('.tab[data-i="0"]').click()
    page.wait_for_function(
        "document.querySelector('#sql').value.includes('draft_marker')")


def test_history_nav_stashes_and_restores_draft(page):
    _select_testpg(page)
    _run_sql(page, "select 1 as a")
    _set_sql(page, "select 999 as unfinished")       # draft on top of history
    page.locator("#sql").focus()
    page.keyboard.press("ControlOrMeta+ArrowUp")     # walk back -> history entry
    page.wait_for_function(
        "document.querySelector('#sql').value === 'select 1 as a'")
    page.keyboard.press("ControlOrMeta+ArrowDown")   # walk forward -> draft restored
    page.wait_for_function(
        "document.querySelector('#sql').value === 'select 999 as unfinished'")


# ---------------------------------------------------------------------------
# 2. Env pills / prod guard (fix: no auto-run on prod)
# ---------------------------------------------------------------------------

def _relative_luminance(rgb: str) -> float:
    match = re.fullmatch(r"rgba?\(([\d.]+), ([\d.]+), ([\d.]+)(?:, [^)]+)?\)", rgb)
    if match:
        channels = [float(value) / 255 for value in match.groups()]
    else:
        # CSS color-mix() retains the modern color(srgb ...) serialization.
        match = re.fullmatch(r"color\(srgb ([\d.]+) ([\d.]+) ([\d.]+)(?: / [^)]+)?\)", rgb)
        assert match, rgb
        channels = [float(value) for value in match.groups()]
    linear = [value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4
              for value in channels]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def _contrast_ratio(locator) -> tuple[str, str, float]:
    fg, bg = locator.evaluate(
        """(el) => {
            const style = getComputedStyle(el);
            return [style.color, style.backgroundColor];
        }"""
    )
    lighter, darker = sorted((_relative_luminance(fg), _relative_luminance(bg)), reverse=True)
    return fg, bg, (lighter + 0.05) / (darker + 0.05)


def test_env_pills_default_dev_and_prod_badge(page_envset):
    page = page_envset
    page.wait_for_selector('.dbrow[data-db="shop"]')
    assert page.locator("#side .pill").count() == 0
    page.locator('.dbrow[data-db="shop"]').click()
    page.wait_for_selector("#esw .ep")
    assert page.locator("#side .pill").count() == 0
    assert "on" in page.locator('#esw .ep[data-env="dev"]').get_attribute("class").split()
    assert "prod" in page.locator('#esw .ep[data-env="prod"]').get_attribute("class").split()
    assert page.locator("#prodBadge").is_hidden()
    page.locator('#esw .ep[data-env="prod"]').click()
    page.wait_for_selector("#prodBadge", state="visible")
    assert page.locator("#side .pill").count() == 0


def test_selected_prod_pills_keep_accessible_contrast_in_light_themes(page_envset):
    page = page_envset
    page.locator('.dbrow[data-db="shop"]').click()
    page.wait_for_selector("#esw .ep")
    page.locator('#esw .ep[data-env="prod"]').click()
    page.locator(".vg-switcher-mode").click()
    assert page.evaluate("document.documentElement.dataset.mode") == "light"

    for theme in ("slate", "signal"):
        if theme == "signal":
            page.locator(".vg-switcher-trigger").click()
            page.get_by_role("menuitemradio", name="Signal").click()
        assert page.evaluate("document.documentElement.dataset.theme") == theme
        fg, bg, ratio = _contrast_ratio(page.locator('#esw .ep[data-env="prod"]').first)
        assert page.locator('#esw .ep[data-env="prod"]').evaluate('''el => {
            const probe = document.createElement('span');
            probe.style.color = 'var(--production-fg)';
            probe.style.backgroundColor = 'var(--production-selection)';
            el.append(probe);
            const actual = getComputedStyle(el), expected = getComputedStyle(probe);
            const matches = actual.color === expected.color && actual.backgroundColor === expected.backgroundColor;
            probe.remove(); return matches;
        }''')
        assert ratio >= 4.5, (theme, fg, bg, ratio)


def test_prod_env_switch_does_not_autorun(page_envset):
    page = page_envset
    page.wait_for_selector('.dbrow[data-db="shop"]')
    page.locator('.dbrow[data-db="shop"]').click()
    page.wait_for_selector("#esw .ep")
    _run_sql(page, "select 1 as a")
    queries = []
    page.on("request", lambda r: "/api/query" in r.url and queries.append(r.url))
    page.locator('#esw .ep[data-env="prod"]').click()
    page.wait_for_selector("#prodBadge")                   # persistent connection context
    assert page.locator("#toast").is_hidden()
    page.wait_for_timeout(700)
    assert queries == []                                   # no auto-run happened
    assert page.locator("#grid table").count() == 0        # new prod group is empty


def test_nonprod_env_switch_restores_without_autorun(page_envset):
    page = page_envset
    page.wait_for_selector('.dbrow[data-db="shop"]')
    page.locator('.dbrow[data-db="shop"]').click()
    page.wait_for_selector("#esw .ep")
    _run_sql(page, "select 1 as a")
    page.locator('#esw .ep[data-env="prod"]').click()      # -> prod (no run)
    page.wait_for_selector("#prodBadge")
    assert page.locator("#toast").is_hidden()
    queries = []
    page.on("request", lambda r: "/api/query" in r.url and queries.append(r.url))
    page.locator('#esw .ep[data-env="dev"]').click()       # -> dev restores
    page.wait_for_selector("#grid table tbody tr")
    page.wait_for_timeout(300)
    assert queries == []
    assert page.locator("#sql").input_value() == "select 1 as a"
    assert page.locator('#grid td[data-v="1"]').count() == 1


def test_neptune_connection_opens_starter_without_autorun(page_neptune):
    page = page_neptune
    queries = []
    def query_response(route):
        queries.append(route.request.post_data_json)
        route.fulfill(json={
            "columns": [], "rows": [], "rowCount": 0, "truncated": False,
            "elapsedMs": 1, "engine": "neptune",
            "sql": "MATCH (n) RETURN n LIMIT 25", "downloadBytes": 14,
            "sizeIsEstimated": False,
        })
    page.route("**/api/query", query_response)

    _select_testpg(page)
    _set_sql(page, "select 42 as draft")
    page.locator('.dbrow[data-db="graph"]').click()
    assert page.locator("#sql").input_value() == "MATCH (n) RETURN n LIMIT 25"
    assert page.locator("#status").is_hidden()
    tabs = page.evaluate("JSON.parse(localStorage.getItem('qy_tabs'))")
    assert [(tab["db"], tab["env"], tab["sql"]) for tab in tabs] == [
        ("testpg", "test", "select 42 as draft"),
        ("graph", "dev", "MATCH (n) RETURN n LIMIT 25")
    ]

    page.locator('#esw .ep[data-env="local"]').click()
    assert page.locator("#sql").input_value() == "MATCH (n) RETURN n LIMIT 25"
    page.wait_for_selector("#status", state="visible")
    tabs = page.evaluate("JSON.parse(localStorage.getItem('qy_tabs'))")
    assert [(tab["db"], tab["env"]) for tab in tabs] == [
        ("testpg", "test"), ("graph", "dev"), ("graph", "local")
    ]

    page.locator('#esw .ep[data-env="dev"]').click()
    tabs = page.evaluate("JSON.parse(localStorage.getItem('qy_tabs'))")
    assert len(tabs) == 3
    assert page.locator("#sql").input_value() == "MATCH (n) RETURN n LIMIT 25"

    page.locator('#esw .ep[data-env="prod"]').click()
    page.wait_for_selector("#prodBadge")
    assert page.locator("#toast").is_hidden()
    assert page.locator("#sql").input_value() == "MATCH (n) RETURN n LIMIT 25"
    page.wait_for_timeout(200)
    assert [(q["db"], q["env"]) for q in queries] == [("graph", "local"), ("graph", "dev")]
    page.locator('#esw .ep[data-env="dev"]').click()
    page.wait_for_selector("#status", state="visible")
    assert [(query["db"], query["env"]) for query in queries] == [("graph", "local"), ("graph", "dev")]


def test_local_env_sorts_first_and_is_default_without_dev(page_envset_local):
    # "stash" registers prod before local, and has no dev env — local must
    # still be the leftmost pill/tab and the default-selected env (issue #44).
    page = page_envset_local
    page.wait_for_selector('.dbrow[data-db="stash"]')
    assert page.locator("#side .pill").count() == 0
    page.locator('.dbrow[data-db="stash"]').click()
    page.wait_for_selector("#esw .ep")
    assert page.locator("#side .pill").count() == 0
    eps = page.locator("#esw .ep")
    assert [eps.nth(i).get_attribute("data-env") for i in range(eps.count())] == ["local", "prod"]
    assert "on" in eps.nth(0).get_attribute("class").split()


def test_missing_group_env_sibling_stays_in_one_sidebar_env_set(page_missing_group):
    page = page_missing_group
    page.wait_for_selector('.dbrow[data-db="queue"]')
    assert page.locator('.dbrow[data-db="queue"]').count() == 1
    page.locator('.dbrow[data-db="queue"]').click()
    page.wait_for_selector("#esw .ep")
    eps = page.locator("#esw .ep")
    assert [eps.nth(i).get_attribute("data-env") for i in range(eps.count())] == ["local", "dev"]
    group = page.locator('[data-grp]', has_text="acme")
    assert group.count() == 1


MIXED_ENGINE_TOML = f"""
[shop]
url = "{TEST_DB_URL}"
engine = "postgres"
group = "acme"

[cache]
url = "redis://127.0.0.1:6379/0"
engine = "redis"
group = "acme"

[scratch]
url = "sqlite:///scratch.db"
engine = "sqlite"
group = "acme"
"""


def test_sidebar_groups_mixed_engines_under_workspace_group(_pw_browser, tmp_path):
    with _running_gui(tmp_path, extra_conn=MIXED_ENGINE_TOML) as url:
        ctx, page = _mk_page(_pw_browser, url)
        try:
            page.wait_for_selector('.dbrow[data-db="shop"]')
            assert page.locator("[data-engine]").count() == 0
            assert page.locator('.dbrow[data-db="shop"] small').inner_text() == "postgres"
            assert page.locator('.dbrow[data-db="cache"] small').inner_text() == "redis"
            assert page.locator('.dbrow[data-db="scratch"] small').inner_text() == "sqlite"
            names = [el.get_attribute("data-db") for el in page.locator(".dbrow").all()]
            assert names.index("shop") < names.index("scratch") < names.index("cache")
            assert page.locator("#side .pill").count() == 0
            errors = [e for e in page._console_errors
                      if "Failed to load resource" not in e and "net::ERR_" not in e]
            assert not errors, f"console errors: {errors}"
        finally:
            ctx.close()


# ---------------------------------------------------------------------------
# 2b. Proxy status badges (issue #101) — GUI must show observed, server-sourced
# proxy state, not something the frontend infers on its own.
# ---------------------------------------------------------------------------

PROXY_ENVSET_TOML = f"""
[shop_dev]
url = "{TEST_DB_URL}"
engine = "postgres"
env = "dev"
db = "shop"
group = "acme"
ssh_host = "bastion.example.com"
ssh_user = "ec2-user"

[shop_prod]
url = "{TEST_DB_URL}"
engine = "postgres"
env = "prod"
production = true
db = "shop"
group = "acme"
"""


@contextmanager
def _proxied_envset_page(browser, tmp_path, monkeypatch, *, enabled: bool, discovered: bool, reachable: bool = True):
    """Exercise the UI's server-reported proxy DTO with either real backend.

    Transport/proxy decisions have native runtime tests; this fixture controls
    the observed backend state at the HTTP boundary rather than monkeypatching
    Python objects that a Rust subprocess cannot see.
    """
    monkeypatch.setenv("QUARRY_CONFIG", str(tmp_path / "config.toml"))
    (tmp_path / "config.toml").write_text("", encoding="utf-8")
    state = {"proxied": enabled and discovered and reachable}
    with _running_gui(tmp_path, extra_conn=PROXY_ENVSET_TOML) as url:
        ctx = english_browser_context(browser, viewport={"width": 1280, "height": 900})
        stub_cdn(ctx)
        stub_events(ctx)

        def connections(route):
            response = route.fetch()
            payload = response.json()
            for group in payload["groups"]:
                for item in group["items"]:
                    for env in item["envs"]:
                        env["proxied"] = bool(state["proxied"] and item["db"] == "shop" and env["env"] == "dev" and env["ssh"])
            route.fulfill(response=response, json=payload)

        ctx.route("**/api/connections", connections)
        # Selecting an SSH sibling must not dial a fixture bastion; these tests
        # validate indicator presentation, not an actual tunnel lifecycle.
        ctx.route("**/api/tables?*", lambda route: route.fulfill(json={"engine": "postgres", "tables": [], "capped": False}))
        ctx.route("**/api/health?*", lambda route: route.fulfill(json={"ok": True}))
        page = ctx.new_page()
        page._console_errors = []
        page.on("pageerror", lambda error: page._console_errors.append(str(error)))
        page.goto(url, wait_until="networkidle")
        try:
            yield page, state
            assert not page._console_errors
        finally:
            ctx.close()



def test_proxy_badge_shown_only_on_the_tunneled_env_when_proxy_active(_pw_browser, tmp_path, monkeypatch):
    with _proxied_envset_page(_pw_browser, tmp_path, monkeypatch, enabled=True, discovered=True) as (page, _state):
        page.wait_for_selector('.dbrow[data-db="shop"]')
        page.locator('.dbrow[data-db="shop"]').click()
        page.wait_for_selector("#esw .ep")
        # shop_dev has a live, actually-proxied tunnel -> badge visible
        page.wait_for_selector('[data-testid="proxy-badge"][data-db="shop"][data-env="dev"]')
        # shop_prod has no ssh_host at all -> never a candidate for the badge
        assert page.locator('[data-testid="proxy-badge"][data-db="shop"][data-env="prod"]').count() == 0


def test_proxy_badge_hidden_when_workspace_toggle_off(_pw_browser, tmp_path, monkeypatch):
    with _proxied_envset_page(_pw_browser, tmp_path, monkeypatch, enabled=False, discovered=True) as (page, _state):
        page.wait_for_selector('.dbrow[data-db="shop"]')
        page.locator('.dbrow[data-db="shop"]').click()
        page.wait_for_selector("#esw .ep")
        assert page.locator('[data-testid="proxy-badge"]').count() == 0


def test_proxy_badge_hidden_when_nothing_discovered(_pw_browser, tmp_path, monkeypatch):
    with _proxied_envset_page(_pw_browser, tmp_path, monkeypatch, enabled=True, discovered=False) as (page, _state):
        page.wait_for_selector('.dbrow[data-db="shop"]')
        page.locator('.dbrow[data-db="shop"]').click()
        page.wait_for_selector("#esw .ep")
        assert page.locator('[data-testid="proxy-badge"]').count() == 0


def test_proxy_badge_follows_server_state_across_reload(_pw_browser, tmp_path, monkeypatch):
    """The badge is a live reflection of server state (not cached client-side):
    the underlying tunnel fact changing and reloading must flip the badge too."""
    with _proxied_envset_page(_pw_browser, tmp_path, monkeypatch, enabled=True, discovered=True) as (page, state):
        page.wait_for_selector('.dbrow[data-db="shop"]')
        page.locator('.dbrow[data-db="shop"]').click()
        page.wait_for_selector("#esw .ep")
        page.wait_for_selector('[data-testid="proxy-badge"][data-db="shop"][data-env="dev"]')

        state["proxied"] = False
        page.reload(wait_until="networkidle")
        page.wait_for_selector('.dbrow[data-db="shop"]')
        assert page.locator('[data-testid="proxy-badge"]').count() == 0


# ---------------------------------------------------------------------------
# 3. Request race (fix: latest-wins — a stale slow response never overwrites)
# ---------------------------------------------------------------------------

def test_stale_slow_response_does_not_overwrite(page):
    _select_testpg(page)
    _set_sql(page, "select pg_sleep(1.2), 'slow' as tag")
    page.locator("#runBtn").click()                       # slow query in flight
    _set_sql(page, "select 'fast' as tag")
    page.locator("#runBtn").click()                       # newer query wins
    page.wait_for_selector('#grid td[data-v="fast"]')
    page.wait_for_timeout(1600)                           # let the slow response land
    assert page.locator('#grid td[data-v="fast"]').count() == 1
    assert page.locator('#grid td[data-v="slow"]').count() == 0


# ---------------------------------------------------------------------------
# 4. Sort (fix: numeric strings sort numerically; 3rd click restores; reset on new result)
# ---------------------------------------------------------------------------

def test_sort_numeric_strings_and_third_click_restores(page):
    _select_testpg(page)
    _run_sql(page, "select n from (values ('9'),('10'),('2')) as v(n)")
    assert _col_values(page) == ["9", "10", "2"]
    th = page.locator('#grid th[data-i="0"]')
    th.click()                                            # asc, numeric-aware
    assert _col_values(page) == ["2", "9", "10"]
    page.locator('#grid th[data-i="0"]').click()          # desc
    assert _col_values(page) == ["10", "9", "2"]
    page.locator('#grid th[data-i="0"]').click()          # 3rd click -> original order
    assert _col_values(page) == ["9", "10", "2"]
    assert page.locator("#grid th .ar").count() == 0      # arrow cleared


def test_new_result_resets_sort_state(page):
    _select_testpg(page)
    _run_sql(page, "select n from (values ('9'),('2')) as v(n)")
    page.locator('#grid th[data-i="0"]').click()
    assert page.locator("#grid th .ar").count() == 1
    _run_sql(page, "select 1 as a")
    assert page.locator("#grid th .ar").count() == 0


# ---------------------------------------------------------------------------
# 5. Sidebar: table filter box
# ---------------------------------------------------------------------------

def test_table_filter_box(page):
    _select_testpg(page)
    page.locator(".sidebar-searchbar .tsearch").fill("cust")
    assert page.locator('.search-object').filter(has_text='customers').is_visible()
    assert page.locator('.search-object').filter(has_text='orders').count() == 0
    page.locator(".sidebar-searchbar .tsearch").fill("")
    assert page.locator('#tbl-panel .tname[data-t="orders"]').is_visible()


def test_sidebar_search_is_global_restores_tree_and_does_not_fetch(page_envset, tmp_path):
    page = page_envset
    page.route('**/api/queries', lambda route: route.fulfill(json=[dict(
        name='find-line', db='shop', desc='查找 LINE 记忆', sql='SELECT 1', params=[])]))
    page.reload(wait_until='networkidle')
    _select_testpg(page)
    page.locator('[data-t="customers"]').wait_for()
    _set_sql(page, 'select 77 as preserved_draft')
    page.locator('.dbrow[data-db="shop"]').click()
    page.locator('#tbl-panel[data-db="shop"] [data-t="customers"]').wait_for()
    # Capture all persisted expansion state; searching must not write it.
    before = page.evaluate('localStorage.qy_collapsed')
    active = page.locator('#tabs [aria-selected="true"]').get_attribute('title')
    requests = []
    page.on('request', lambda request: requests.append(request.url) if '/api/' in request.url else None)
    search = page.locator('.sidebar-searchbar input')
    search.fill('customers')
    results = page.locator('.sidebar-search-results')
    assert results.locator('.search-db').all_text_contents() == ['testpg', 'shop']
    assert results.locator('.search-object').count() >= 2
    page.screenshot(path=str(tmp_path / 'global-search.png'))
    search.fill('LINE')
    assert results.locator('[data-q="find-line"]').is_visible()
    assert results.locator('.search-db').inner_text() == 'shop'
    search.fill('does-not-exist-xyz')
    assert 'No matches' in results.inner_text()
    search.press('Escape')
    assert page.evaluate('localStorage.qy_collapsed') == before
    assert page.locator('#tabs [aria-selected="true"]').get_attribute('title') == active
    assert not requests
    search.fill('customers')
    results.locator('.search-object').first.click()
    page.wait_for_selector('#grid table')
    assert page.locator('#qtitle').inner_text() == 'testpg'
    assert page.evaluate("JSON.parse(localStorage.qy_tabs).some(tab => tab.sql === 'select 77 as preserved_draft')")
    sql = page.locator('#sql').input_value()
    page.get_by_role('button', name='Collapse all', exact=True).click()
    assert search.input_value() == ''
    assert page.locator('#sql').input_value() == sql
    assert page.locator('.sidebar-tree > div > .gbody').evaluate_all('els => els.every(el => getComputedStyle(el).display === "none")')


# ---------------------------------------------------------------------------
# 6. Grid states: empty result, truncation badge
# ---------------------------------------------------------------------------

def test_zero_rows_empty_state(page):
    _select_testpg(page)
    _set_sql(page, "select * from customers where false")
    page.locator("#runBtn").click()
    page.wait_for_selector('#grid .empty:has-text("0")')
    assert page.locator('#grid thead th[data-i="0"]').inner_text().startswith('id')


def test_lossless_numeric_sort_and_export(page, tmp_path):
    _select_testpg(page)
    _set_sql(page, "SELECT * FROM (VALUES (9007199254740993::bigint, "
             "0.123456789012345678901::numeric), (9007199254740992, "
             "0.123456789012345678902)) AS t(id,amount)")
    page.locator('#runBtn').click()
    page.wait_for_function("document.querySelector('#grid tbody td:nth-child(2)')?.textContent === '9007199254740993'")
    page.locator('#grid th[data-i="0"]').click()
    page.wait_for_function("document.querySelector('#grid tbody td:nth-child(2)')?.textContent === '9007199254740992'")
    with page.expect_download() as event:
        page.locator('#jsonBtn').click()
    path = tmp_path / 'exact.json'
    event.value.save_as(str(path))
    rows = json.loads(path.read_text())
    assert rows == [
        {'id': '9007199254740992', 'amount': '0.123456789012345678902'},
        {'id': '9007199254740993', 'amount': '0.123456789012345678901'},
    ]
    with page.expect_download() as event:
        page.locator('#csvBtn').click()
    csv_path = tmp_path / 'exact.csv'
    event.value.save_as(str(csv_path))
    assert '9007199254740993,0.123456789012345678901' in csv_path.read_text(encoding='utf-8-sig')
    # Both sort directions and restoring original order share the same result.
    page.locator('#grid th[data-i="0"]').click()
    page.locator('#grid th[data-i="0"]').click()
    assert _col_values(page)[0] == '9007199254740993'


def test_empty_columns_and_duplicate_names_export(page, tmp_path):
    _select_testpg(page)
    _set_sql(page, 'SELECT 1 AS "a,b", 2 AS id, 3 AS id WHERE false')
    page.locator('#runBtn').click()
    page.wait_for_selector('#grid .empty:has-text("0")')
    assert page.locator('#grid th[data-i]').count() == 3
    assert page.locator('#grid th[data-i="2"]').inner_text().startswith('id_2')
    with page.expect_download() as event:
        page.locator('#csvBtn').click()
    path = tmp_path / 'empty.csv'
    event.value.save_as(str(path))
    assert path.read_text(encoding='utf-8-sig') == '"a,b",id,id_2'


def test_truncated_badge_shows(page):
    _select_testpg(page)
    _run_sql(page, "select * from generate_series(1,600)")
    page.wait_for_selector("#status .tr")                 # "truncated to cap"
    assert page.locator("#grid tbody tr").count() == 500  # default maxRows


# ---------------------------------------------------------------------------
# 6a. Status bar: download size + avg speed (issue #106, built on #104's
#     downloadBytes/sizeIsEstimated)
# ---------------------------------------------------------------------------

def test_status_bar_shows_download_size_and_speed(page):
    _select_testpg(page)
    _run_sql(page, "select * from customers")
    dl = page.locator("#dlSize")
    speed = page.locator("#avgSpeed")
    dl.wait_for()
    # postgres goes through psql's subprocess stdout, so its byte count is an
    # approximation — both fields carry the '≈' prefix and an explanatory tooltip
    assert dl.inner_text().strip().startswith("≈")
    assert speed.inner_text().strip().startswith("≈")
    assert speed.inner_text().strip().endswith("/s")
    assert dl.get_attribute("title")
    assert speed.get_attribute("title")


def test_status_bar_metric_tooltips(page):
    # every status-bar metric explains itself on hover (same native `title`
    # pattern as the large-result session notice). The toolbar cap is per
    # fetch, so the rows tip must not just repeat the visible count.
    _select_testpg(page)
    page.select_option("#maxRows", "100")
    _run_sql(page, "select * from generate_series(1,250)")
    page.wait_for_selector("#statusTruncated")
    tips = {
        "#statusRows": "per-fetch",
        "#statusElapsed": "Wall time",
        "#dlSize": "Payload size",
        "#avgSpeed": "throughput",
        "#statusTruncated": "max-rows cap",
        "#loadMoreBtn": "next page",
        "#statusTarget": "Connection",
        "#maxRows": "per fetch",
    }
    for sel, needle in tips.items():
        title = page.locator(sel).get_attribute("title") or ""
        assert needle.lower() in title.lower(), (sel, title)
    assert "estimated" in (page.locator("#dlSize").get_attribute("title") or "").lower()
    assert "estimated" in (page.locator("#avgSpeed").get_attribute("title") or "").lower()


def test_load_more_paginates_truncated_result(page):
    # real pagination (issue: grid "load more" beyond the max-rows cap)
    _select_testpg(page)
    page.select_option("#maxRows", "100")
    _run_sql(page, "select * from generate_series(1,250)")
    page.wait_for_selector("#status .tr")
    assert page.locator("#grid tbody tr").count() == 100
    load_more = page.locator("#loadMoreBtn")
    load_more.wait_for()

    load_more.click()
    page.wait_for_function("document.querySelectorAll('#grid tbody tr').length === 200")
    assert page.locator("#status .tr").count() == 1       # still truncated (50 rows left)
    assert page.locator("#loadMoreBtn").count() == 1

    load_more.click()                                       # tail page: the remaining 50 rows
    page.wait_for_function("document.querySelectorAll('#grid tbody tr').length === 250")
    assert page.locator("#status .tr").count() == 0        # no longer truncated
    assert page.locator("#loadMoreBtn").count() == 0        # button gone once fully loaded

    # rows are contiguous, not duplicated / reshuffled by the two page fetches
    assert _col_values(page) == [str(n) for n in range(1, 251)]


_UNIT_BYTES = {"B": 1, "KB": 1024, "MB": 1024 * 1024}


def _parse_bytes(text: str) -> float:
    n, unit = re.search(r"([\d.]+)\s*(B|KB|MB)", text).groups()
    return float(n) * _UNIT_BYTES[unit]


def test_load_more_accumulates_download_size_and_speed(page):
    # each "load more" page must ADD to downloadBytes/avg speed, not reset them
    # to the new page alone (same accumulation rule as elapsedMs)
    _select_testpg(page)
    page.select_option("#maxRows", "100")
    _run_sql(page, "select * from generate_series(1,250)")
    page.wait_for_selector("#status .tr")
    dl_before = _parse_bytes(page.locator("#dlSize").inner_text())

    page.locator("#loadMoreBtn").click()
    page.wait_for_function("document.querySelectorAll('#grid tbody tr').length === 200")
    dl_after_1 = _parse_bytes(page.locator("#dlSize").inner_text())
    assert dl_after_1 > dl_before

    page.locator("#loadMoreBtn").click()
    page.wait_for_function("document.querySelectorAll('#grid tbody tr').length === 250")
    dl_after_2 = _parse_bytes(page.locator("#dlSize").inner_text())
    assert dl_after_2 > dl_after_1

    # avg speed re-derives from the accumulated totals, not just the last page
    speed_text = page.locator("#avgSpeed").inner_text()
    assert speed_text.endswith("/s")
    assert _parse_bytes(speed_text.removesuffix("/s")) > 0


def test_load_more_keeps_active_sort_applied(page):
    # fix: loading more while the grid is sorted must re-sort the combined
    # rows, not just append the next page's raw SQL order under a stale arrow
    _select_testpg(page)
    page.select_option("#maxRows", "100")
    _run_sql(page, "select * from generate_series(1,250)")
    page.wait_for_selector("#status .tr")
    th = page.locator('#grid th[data-i="0"]')
    th.click()                                              # asc
    th.click()                                              # desc: 100..1
    assert _col_values(page) == [str(n) for n in range(100, 0, -1)]

    page.locator("#loadMoreBtn").click()
    page.wait_for_function("document.querySelectorAll('#grid tbody tr').length === 200")
    assert page.locator("#grid th .ar").count() == 1        # sort indicator still active
    assert _col_values(page) == [str(n) for n in range(200, 0, -1)]

    page.locator("#loadMoreBtn").click()
    page.wait_for_function("document.querySelectorAll('#grid tbody tr').length === 250")
    assert _col_values(page) == [str(n) for n in range(250, 0, -1)]


# ---------------------------------------------------------------------------
# 7. History: empty toast, search filter
# ---------------------------------------------------------------------------

def test_history_empty_keeps_conversations_accessible(page):
    page.locator("#histBtn").click()
    page.get_by_test_id("history-queries").wait_for()
    assert page.locator(".modal .hitem").count() == 0
    assert page.get_by_test_id("history-conversations").is_visible()


def test_history_search_filters(page):
    _select_testpg(page)
    _run_sql(page, "select 11 as aa_marker")
    _run_sql(page, "select 22 as bb_marker")
    page.locator("#histBtn").click()
    page.wait_for_selector(".modal .hitem")
    page.locator(".modal .hsearch").fill("aa_marker")
    page.wait_for_function(
        "document.querySelectorAll('.modal .hitem').length === 1")
    assert "aa_marker" in page.locator(".modal .hitem").inner_text()


# ---------------------------------------------------------------------------
# 8. EXPLAIN guard without a connection
# ---------------------------------------------------------------------------

def test_explain_without_connection_toasts(page):
    page.locator("#expBtn").click()
    page.wait_for_selector("#toast", state="visible")
    assert page.locator(".modal").count() == 0


# ---------------------------------------------------------------------------
# 9. Cell modal: JSON tree
# ---------------------------------------------------------------------------

def test_cell_json_opens_tree_modal(page):
    _select_testpg(page)
    _run_sql(page, """select '{"a":1,"b":[1,2,3]}'::jsonb as blob""")
    page.locator("#grid td.json").dblclick()
    tree = page.locator(".modal details.jt")
    tree.wait_for()                                        # tree exists but is lazy/collapsed
    assert page.locator(".modal .jk", has_text="a").count() == 0
    summary = tree.locator("summary")
    summary.hover()
    assert summary.get_attribute("title") == "Expand group"
    summary.click()
    page.wait_for_function("document.querySelector('.modal details.jt > summary')?.title === 'Collapse group'")
    page.wait_for_selector(".modal .jk")                  # children mount only after expansion
    assert page.locator(".modal .jk", has_text="a").count() >= 1
    page.keyboard.press("Escape")
    page.wait_for_selector(".modal", state="detached")


def test_large_cell_is_bounded_in_dom_and_kept_session_only(page):
    _select_testpg(page)
    _run_sql(page, "select repeat('x', 600000) as payload")

    cell = page.locator('#grid td[data-truncated="true"]')
    cell.wait_for()
    assert len(cell.inner_text()) == 512
    assert cell.inner_text().endswith("…")
    assert cell.get_attribute("data-v") is None            # no full-value DOM attribute copy
    assert "600000" not in (cell.get_attribute("title") or "")
    assert page.evaluate("document.querySelector('#grid').innerHTML.length") < 5_000
    assert page.locator("#resultNotSaved").is_visible()
    assert page.evaluate("JSON.parse(localStorage.getItem('qy_tabres'))") == [None]

    # Row detail is bounded too; the explicit cell inspector starts at one
    # 20k chunk instead of mounting the entire 600k value.
    page.locator("#grid td.rownum").click()
    detail = page.locator('.modal td[data-truncated="true"]')
    assert len(detail.inner_text()) == 512
    page.keyboard.press("Escape")
    cell.dblclick()
    modal_preview = page.locator(".modal pre")
    modal_preview.wait_for()
    assert len(modal_preview.inner_text()) == 20_000
    assert page.locator(".modal .ciactions", has_text="Show more").count() == 1


def test_large_cell_copy_uses_full_value_not_preview(page_clip):
    page = page_clip
    _select_testpg(page)
    _run_sql(page, "select repeat('x', 600000) as payload")
    cell = page.locator('#grid td[data-truncated="true"]')
    cell.dblclick()
    page.locator("#cpy").click()
    page.wait_for_selector(".modal", state="detached")
    assert page.evaluate("navigator.clipboard.readText().then(v => v.length)") == 600_000


# ---------------------------------------------------------------------------
# 10. Grid keyboard navigation
# ---------------------------------------------------------------------------

def test_grid_keyboard_nav_and_enter_opens_modal(page):
    _select_testpg(page)
    _run_sql(page, "select * from customers order by id")
    first = page.locator("#grid tbody tr").first.locator("td:not(.rownum)").first
    first.click()
    page.wait_for_selector("#grid td.sel")
    page.keyboard.press("ArrowRight")
    page.keyboard.press("ArrowDown")
    pos = page.evaluate(
        "(() => { const td = document.querySelector('#grid td.sel');"
        "return {row: td.parentElement.sectionRowIndex, col: td.cellIndex}; })()")
    assert pos == {"row": 1, "col": 2}
    page.keyboard.press("Enter")                          # open the selected cell
    page.wait_for_selector(".modal")
    page.keyboard.press("Escape")
    page.wait_for_selector(".modal", state="detached")


# ---------------------------------------------------------------------------
# 11. Persistence across reloads: theme, editor+result, group collapse
# ---------------------------------------------------------------------------

def test_theme_persists_after_reload(page):
    page.locator(".vg-switcher-mode").click()
    assert page.evaluate("document.documentElement.dataset.mode") == "light"
    page.reload(wait_until="networkidle")
    assert page.evaluate("document.documentElement.dataset.mode") == "light"


def test_editor_and_result_restored_after_reload(page):
    _select_testpg(page)
    _run_sql(page, "select 41+1 as answer")
    page.wait_for_selector('#grid td[data-v="42"]')
    page.reload(wait_until="networkidle")
    page.wait_for_selector('.dbrow.on[data-db="testpg"]')     # connection restored
    assert page.locator("#sql").input_value() == "select 41+1 as answer"
    page.wait_for_selector('#grid td[data-v="42"]')           # result grid restored
    assert page.locator("#qtitle").inner_text() == "testpg"


def test_group_collapse_persists_after_reload(page):
    page.wait_for_selector("#side [data-grp]")
    page.locator("#side [data-grp]").first.click()            # collapse
    assert page.locator("#side .gbody").first.is_hidden()
    page.reload(wait_until="networkidle")
    page.wait_for_selector("#side [data-grp]")
    assert page.locator("#side .gbody").first.is_hidden()


# ---------------------------------------------------------------------------
# 12. Saved query without params runs on click
# ---------------------------------------------------------------------------

def test_saved_query_without_params_runs_directly(page_noparam):
    page = page_noparam
    page.wait_for_selector('.qname[data-q="all-cust"]')
    page.locator('.qname[data-q="all-cust"]').click()
    page.wait_for_selector("#grid table tbody tr")            # ran without a modal
    assert page.locator(".modal").count() == 0
    assert page.locator("#grid tbody tr").count() == 3
    assert "customers" in page.locator("#sql").input_value().lower()
    assert page.locator('[data-qsrc="testpg"]').inner_text() == "testpg"
    page.get_by_role('button', name='Collapse all', exact=True).click()
    assert page.locator('#grid tbody tr').count() == 3
    page.reload(wait_until='networkidle')
    assert page.locator('#sql').get_attribute('readonly') is not None
    assert page.locator('#grid tbody tr').count() == 3


def test_saved_queries_group_by_logical_db(_pw_browser, tmp_path):
    queries = {
        "session-west": "-- @name: session-west\n-- @db: shop_dev\nSELECT 1\n",
        "session-east": "-- @name: session-east\n-- @db: shop_prod\nSELECT 1\n",
        "all-cust": "-- @name: all-cust\n-- @db: testpg\nSELECT 1\n",
    }
    with _running_gui(tmp_path, extra_conn=ENVSET_TOML, seed_queries=queries) as url:
        ctx, page = _mk_page(_pw_browser, url)
        try:
            page.wait_for_selector('.qname[data-q="session-west"]')
            assert page.locator('[data-qsrc="shop"]').count() == 1
            assert page.locator('[data-qsrc="shop_dev"]').count() == 0
            assert page.locator('[data-qsrc="testpg"]').count() == 1
            shop = page.locator('[data-qsrc="shop"]').locator("xpath=..")
            assert shop.locator('.qname[data-q="session-west"]').count() == 1
            assert shop.locator('.qname[data-q="session-east"]').count() == 1
            assert shop.locator('.qname[data-q="all-cust"]').count() == 0
            assert all('queries' in title.lower() for title in page.locator('[data-saved-ws]').all_inner_texts())
            errors = [e for e in page._console_errors
                      if "Failed to load resource" not in e and "net::ERR_" not in e]
            assert not errors, f"console errors: {errors}"
        finally:
            ctx.close()


def test_saved_query_result_persisted_under_producing_connection(page_saved_multi):
    """A saved query runs on ITS OWN connection (testpg). When launched from a tab
    bound to a different connection (shop@dev), the result must be tagged & persisted
    under the producing connection (testpg), never the tab's previous connection."""
    page = page_saved_multi
    page.wait_for_selector('.dbrow[data-db="shop"]')
    page.locator('.dbrow[data-db="shop"]').click()            # bind the active tab to shop@dev
    page.wait_for_selector("#esw .ep")
    _set_sql(page, 'select 7 as keep_shop_draft')
    page.wait_for_selector('.qname[data-q="all-cust"]')
    page.locator('.qname[data-q="all-cust"]').click()         # run in the testpg group
    page.wait_for_selector("#grid table tbody tr")
    saved = page.evaluate("JSON.parse(localStorage.getItem('qy_tabres'))")
    assert saved[1]["db"] == "testpg"                         # producing conn, not shop
    tabs = page.evaluate("JSON.parse(localStorage.getItem('qy_tabs'))")
    assert tabs[0]["db"] == "shop"
    assert tabs[0]["sql"] == "select 7 as keep_shop_draft"
    assert tabs[1]["db"] == "testpg"
    # and it survives a reload under the producing connection
    page.reload(wait_until="networkidle")
    page.wait_for_selector('.dbrow[data-db="testpg"].on')
    page.wait_for_selector("#grid table tbody tr")
    assert page.locator("#grid tbody tr").count() == 3


# ---------------------------------------------------------------------------
# 13. Autocomplete: table.column via /api/columns
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("late_source", ["input_frame", "column_lookup"])
def test_autocomplete_escape_blocks_late_refresh(page, late_source):
    _select_testpg(page)
    ta = page.locator("#sql")
    ta.fill("sel")
    page.wait_for_selector(".acbox", state="visible")
    if late_source == "input_frame":
        page.evaluate("""() => {
            window.originalRaf = window.requestAnimationFrame;
            window.pendingFrames = [];
            window.requestAnimationFrame = cb => {
                window.pendingFrames.push(cb); return 999999;
            };
        }""")
        ta.type("e")
    else:
        page.evaluate("""() => {
            const originalFetch = window.fetch;
            window.fetch = (...args) => String(args[0]).includes('/api/columns?')
                ? new Promise(resolve => {
                    window.releaseColumns = () => resolve(new Response(
                        JSON.stringify({columns: ['name', 'email']}),
                        {headers: {'Content-Type': 'application/json'}}));
                }) : originalFetch(...args);
        }""")
        ta.fill("customers.")
        page.wait_for_function("typeof window.releaseColumns === 'function'")
    ta.press("Escape")
    page.wait_for_selector(".acbox", state="hidden")
    page.evaluate("""async source => {
        if (source === 'input_frame') {
            window.requestAnimationFrame = window.originalRaf;
            window.pendingFrames.forEach(cb => cb(performance.now()));
        } else {
            window.releaseColumns();
        }
        await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
    }""", late_source)
    assert not page.locator(".acbox").is_visible()
    # Dismissal is temporary: the next edit must offer suggestions again.
    ta.type("c" if late_source == "input_frame" else "n")
    page.wait_for_selector(".acbox", state="visible")
    assert page.locator(".acitem", has_text="SELECT" if late_source == "input_frame" else "name").count() >= 1


def test_autocomplete_columns_after_table_dot(page):
    _select_testpg(page)
    page.locator("#sql").focus()
    page.keyboard.type("select customers.")
    page.wait_for_selector(".acbox .acitem .ack-col", timeout=8000)
    items = page.locator(".acbox .acitem").all_inner_texts()
    assert any("id" in it for it in items)
    page.keyboard.press("Escape")                             # close cleanly
    page.wait_for_selector(".acbox", state="hidden")


# ---------------------------------------------------------------------------
# 14. Redis: key tree, badges, filter, inspect
# ---------------------------------------------------------------------------

def test_redis_key_tree_badges_filter_and_inspect(page_redis):
    page = page_redis
    page.wait_for_selector('.dbrow[data-db="testredis"]')
    page.locator('.dbrow[data-db="testredis"]').click()
    page.wait_for_selector('#tbl-panel .tname[data-key="qygui:sess:1"]', timeout=15000)
    folder = page.locator("#tbl-panel .knode").first
    folder.hover()
    assert folder.get_attribute("title") == "Collapse group"
    folder.click()
    assert folder.get_attribute("title") == "Expand group"
    folder.click()
    # tree: qygui -> sess -> leaves; TTL badge on sess:1; type badge on jobs
    leaf1 = page.locator('#tbl-panel .tname[data-key="qygui:sess:1"]')
    assert leaf1.locator(".rbadge.ttl").count() == 1
    jobs = page.locator('#tbl-panel .tname[data-key="qygui:jobs"]')
    assert "list" in jobs.locator(".rbadge").first.inner_text()
    # filter narrows the tree
    page.locator(".sidebar-searchbar .tsearch").fill("jobs")
    assert page.locator('.search-object').filter(has_text='qygui:sess:1').count() == 0
    assert page.locator('.search-object').filter(has_text='qygui:jobs').count() == 1
    page.locator(".sidebar-searchbar .tsearch").fill("")
    # inspect a key -> grid renders, editor shows the inspect marker
    page.wait_for_selector('#tbl-panel .tname[data-key="qygui:sess:1"]')
    page.locator('#tbl-panel .tname[data-key="qygui:sess:1"]').click()
    page.wait_for_selector("#grid table tbody tr")
    assert page.locator("#sql").input_value() == "# qygui:sess:1"
    # redis editor placeholder + EXPLAIN is refused with a toast
    assert "redis" in page.locator("#sql").get_attribute("placeholder")
    page.locator("#expBtn").click()
    page.wait_for_selector("#toast", state="visible")
    assert page.locator(".modal").count() == 0


def test_redis_capped_key_list_shows_notice(page_redis_capped):
    page = page_redis_capped
    page.wait_for_selector('.dbrow[data-db="testredis"]')
    page.locator('.dbrow[data-db="testredis"]').click()
    page.wait_for_selector("#tbl-panel .hmeta", timeout=20000)   # "showing only the first N keys"
    note = page.locator("#tbl-panel .hmeta").inner_text()
    assert any(ch.isdigit() for ch in note)


# ---------------------------------------------------------------------------
# 15. Health-check button: ok + down dots, error tooltip, cached repaint
# ---------------------------------------------------------------------------

def test_health_button_paints_ok_and_down_dots(page_dead):
    page = page_dead
    page.wait_for_selector('.dbrow[data-db="deadpg"]')
    page.locator("#healthBtn").click()
    page.wait_for_selector('.dbrow[data-db="testpg"] .dot.ok', timeout=20000)
    page.wait_for_selector('.dbrow[data-db="deadpg"] .dot.down', timeout=20000)
    row = page.locator('.dbrow[data-db="deadpg"]')
    assert "down" in row.get_attribute("class").split()          # dimmed row
    assert (row.get_attribute("title") or "").strip()            # error tooltip


def test_health_timeout_releases_button_and_allows_a_new_batch(page_sqlite):
    """A stalled network response cannot leave health checking stuck or duplicated.

    All health traffic is intercepted; the native fixture uses only temporary
    SQLite files. Shorten the real AbortSignal timer, preserving abort semantics.
    """
    page = page_sqlite
    page.add_init_script("""const original = AbortSignal.timeout.bind(AbortSignal);
      window.__healthTimeouts = [];
      AbortSignal.timeout = ms => {
        if (ms === 10000) window.__healthTimeouts.push(ms);
        return original(ms === 10000 ? 1500 : ms);
      };""")
    fresh_requests = []
    pending = []
    healthy = [False]

    def health(route):
        if parse_qs(urlparse(route.request.url).query).get('fresh') == ['1']:
            fresh_requests.append(route.request.url)
            if not healthy[0]:
                pending.append(route)
                return
            route.fulfill(json={'ok': True})
        else:
            route.fulfill(json={'ok': None})

    page.route('**/api/health?*', health)
    page.reload(wait_until='networkidle')
    page.wait_for_selector('.dbrow[data-db="notes"]')
    page.evaluate('window.__healthTimeouts = []')
    button = page.locator('#healthBtn')
    # Two immediate clicks must start only one batch, even before another render.
    button.evaluate('el => { el.click(); el.click(); }')
    page.wait_for_function("document.querySelector('#healthBtn').disabled")
    assert button.get_attribute('aria-busy') == 'true'
    assert 'spin' in button.get_attribute('class').split()
    page.wait_for_function("window.__healthTimeouts.length === 2")
    assert len(pending) == len(fresh_requests) == 2
    page.wait_for_function("!document.querySelector('#healthBtn').disabled", timeout=5000)
    assert button.get_attribute('aria-busy') == 'false'
    assert 'spin' not in button.get_attribute('class').split()
    assert len(fresh_requests) == 2
    row = page.locator('.dbrow[data-db="notes"]')
    assert 'down' in row.get_attribute('class').split()
    assert 'time' in (row.get_attribute('title') or '').lower()
    # A new batch can succeed and replace the stale failure tooltip.
    healthy[0] = True
    button.click()
    page.wait_for_selector('.dbrow[data-db="notes"] .dot.ok')
    page.wait_for_function("!document.querySelector('#healthBtn').disabled")
    assert len(fresh_requests) == 4
    assert button.get_attribute('aria-busy') == 'false'
    assert row.get_attribute('title') == ''


def test_health_dots_repaint_from_cache_after_reload(page):
    page.locator("#healthBtn").click()
    page.wait_for_selector('.dbrow[data-db="testpg"] .dot.ok', timeout=20000)
    page.reload(wait_until="networkidle")
    # no click: dots repaint from the backend health cache (cached=1)
    page.wait_for_selector('.dbrow[data-db="testpg"] .dot.ok', timeout=10000)


def test_dead_connection_click_shows_error_panel(page_dead):
    page = page_dead
    page.wait_for_selector('.dbrow[data-db="deadpg"]')
    page.locator('.dbrow[data-db="deadpg"]').click()
    page.wait_for_selector("#tbl-panel .empty", timeout=20000)   # error text, not a spinner
    assert page.locator("#tbl-panel .empty").inner_text().strip()
    page.wait_for_selector('.dbrow[data-db="deadpg"] .dot.down')


# ---------------------------------------------------------------------------
# 16. SWR: cached table list refreshes in the background
# ---------------------------------------------------------------------------

def test_swr_refreshes_stale_table_list(page, pg_exec):
    _select_testpg(page)                                  # populates the backend cache
    pg_exec("CREATE TABLE qyswr_zzz (id int)")
    try:
        page.reload(wait_until="networkidle")             # restore auto-selects testpg
        # cached paint lacks the new table; the SWR fresh fetch brings it in
        page.wait_for_selector('#tbl-panel .tname[data-t="qyswr_zzz"]', timeout=20000)
    finally:
        pg_exec("DROP TABLE IF EXISTS qyswr_zzz")


# ---------------------------------------------------------------------------
# 17. Layout drags persist: sidebar width, editor height, column width
# ---------------------------------------------------------------------------

def _drag(page, selector, dx, dy):
    box = page.locator(selector).bounding_box()
    x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    page.mouse.move(x, y)
    page.mouse.down()
    page.mouse.move(x + dx, y + dy, steps=4)
    page.mouse.up()


def test_sidebar_width_drag_persists(page):
    w0 = page.evaluate("document.querySelector('#side').offsetWidth")
    _drag(page, "#resizer", 80, 0)
    w1 = page.evaluate("document.querySelector('#side').offsetWidth")
    assert w1 >= w0 + 60
    page.reload(wait_until="networkidle")
    assert abs(page.evaluate("document.querySelector('#side').offsetWidth") - w1) <= 2


def test_editor_height_drag_persists(page):
    h0 = page.evaluate("document.querySelector('.edwrap').offsetHeight")
    _drag(page, "#edresizer", 0, 60)
    h1 = page.evaluate("document.querySelector('.edwrap').offsetHeight")
    assert h1 >= h0 + 40
    page.reload(wait_until="networkidle")
    assert abs(page.evaluate("document.querySelector('.edwrap').offsetHeight") - h1) <= 2


def test_column_width_drag(page):
    _select_testpg(page)
    _run_sql(page, "select * from customers order by id")
    w0 = page.evaluate("document.querySelector('#grid th[data-i=\"0\"]').offsetWidth")
    _drag(page, '#grid th[data-i="0"] .rz', 70, 0)
    w1 = page.evaluate("document.querySelector('#grid th[data-i=\"0\"]').offsetWidth")
    assert w1 >= w0 + 50


# ---------------------------------------------------------------------------
# 18. Editor chrome: highlight overlay, placeholder states, tab title, migration
# ---------------------------------------------------------------------------

def test_sql_highlight_overlay(page):
    _set_sql(page, "select 'txt' from t -- note")
    hl = page.evaluate("document.querySelector('#hl').innerHTML")
    assert "tok-kw" in hl and "tok-str" in hl and "tok-cm" in hl


def test_placeholder_states(page):
    ph0 = page.locator("#sql").get_attribute("placeholder")
    assert "Pick a connection" in ph0
    _select_testpg(page)
    ph1 = page.locator("#sql").get_attribute("placeholder")
    assert ph1 != ph0 and "SQL" in ph1


def test_tab_title_shows_db_at_env(page):
    _select_testpg(page)
    page.wait_for_selector(".tab.on")
    assert page.locator(".tab.on").inner_text().startswith("testpg@test")


def test_tab_title_derives_from_sql_table_and_distinguishes_tabs(page):
    _select_testpg(page)
    _set_sql(page, "select * from customers")
    page.wait_for_function(
        "document.querySelector('.tab[data-i=\"0\"] .lbl').textContent.includes('customers')")

    page.locator("#tabAdd").click()                        # inherits testpg@test from tab 0
    _set_sql(page, "select * from orders")
    page.wait_for_function(
        "document.querySelector('.tab[data-i=\"1\"] .lbl').textContent.includes('orders')")

    title0 = page.locator('.tab[data-i="0"] .lbl').inner_text()
    title1 = page.locator('.tab[data-i="1"] .lbl').inner_text()
    assert title0 != title1
    assert "customers" in title0 and "orders" in title1


def test_tab_title_updates_when_sql_switches_table(page):
    _select_testpg(page)
    _set_sql(page, "select * from customers")
    page.wait_for_function(
        "document.querySelector('.tab[data-i=\"0\"] .lbl').textContent.includes('customers')")
    before = page.locator('.tab[data-i="0"] .lbl').inner_text()

    _set_sql(page, "select * from orders")
    page.locator("#runBtn").click()
    _run_result(page)
    page.wait_for_function(
        "document.querySelector('.tab[data-i=\"0\"] .lbl').textContent.includes('orders')")
    after = page.locator('.tab[data-i="0"] .lbl').inner_text()
    assert before != after


def test_legacy_qy_ui_migrates_into_tabs(page):
    page.evaluate(
        "localStorage.setItem('qy_ui', JSON.stringify({sql:'select 5 as mig'}));"
        "localStorage.removeItem('qy_tabs'); localStorage.removeItem('qy_ati');")
    page.reload(wait_until="networkidle")
    page.wait_for_function("document.querySelector('#sql').value === 'select 5 as mig'")


# ---------------------------------------------------------------------------
# 19. Autocomplete: FROM/JOIN narrows to tables only
# ---------------------------------------------------------------------------

def test_autocomplete_from_narrows_to_tables(page):
    _select_testpg(page)
    page.locator("#sql").focus()
    page.keyboard.type("select * from cust")
    page.wait_for_selector(".acbox .acitem")
    kinds = page.evaluate("[...document.querySelectorAll('.acbox .acitem .ack')].map(e=>e.textContent)")
    assert kinds and all(k == "tbl" for k in kinds)       # after FROM: tables only
    page.keyboard.press("Escape")
    page.keyboard.press("ControlOrMeta+a")
    page.keyboard.type("sel")
    page.wait_for_selector(".acbox .acitem .ack-kw")      # bare word: keywords offered


# ---------------------------------------------------------------------------
# 20. Toolbar: loading spinner, maxRows cap, network-error message
# ---------------------------------------------------------------------------

def test_run_shows_loading_spinner(page):
    _select_testpg(page)
    _set_sql(page, "select pg_sleep(0.8), 1 as a")
    page.locator("#runBtn").click()
    page.wait_for_selector("#grid .spin")                 # spinner while running
    page.wait_for_selector("#grid table", timeout=15000)


def test_max_rows_selector_caps_and_persists(page):
    _select_testpg(page)
    page.select_option("#maxRows", "100")
    _run_sql(page, "select * from generate_series(1,200)")
    assert page.locator("#grid tbody tr").count() == 100
    page.wait_for_selector("#status .tr")                 # truncated badge
    page.reload(wait_until="networkidle")
    assert page.locator("#maxRows").input_value() == "100"


@pytest.mark.parametrize('lang', ['en', 'zh'])
def test_row_limit_selector_has_readable_label_and_keyboard_control(page, lang):
    from playwright.sync_api import expect

    _select_testpg(page)
    if lang == 'zh':
        page.locator('.vg-lang-switch').click()
    limit = page.locator('#maxRows')
    assert limit.get_attribute('aria-label') == limit.get_attribute('title')
    assert limit.get_attribute('title')
    page.select_option('#maxRows', '100')
    assert limit.locator('option:checked').inner_text() == ('100 rows' if lang == 'en' else '100 行')
    requests = []
    page.on('request', lambda req: requests.append(req.url) if req.method == 'POST' and
            (req.url.endswith('/api/query') or req.url.endswith('/api/run')) else None)
    limit.focus()
    # Native type-ahead works across platforms without depending on an OS
    # popup, which headless Chromium on macOS does not expose to arrow keys.
    limit.press_sequentially('5000')
    limit.press('Enter')
    expect(limit).to_have_value('5000')
    assert limit.locator('option:checked').inner_text() == ('5000 rows' if lang == 'en' else '5000 行')
    assert not requests
    page.reload(wait_until='networkidle')
    expect(page.locator('#maxRows')).to_have_value('5000')


def test_network_error_shows_readable_message(page):
    _select_testpg(page)
    page.route("**/api/query", lambda route: route.abort())
    _set_sql(page, "select 1")
    page.locator("#runBtn").click()
    page.wait_for_selector("#grid .err")
    msg = page.locator("#grid .err").inner_text().strip()
    assert msg and msg != "{}"                            # not the old JSON.stringify(TypeError)


# ---------------------------------------------------------------------------
# 21. Exports: CSV content (BOM + escaping), JSON content
# ---------------------------------------------------------------------------

def test_csv_export_content_bom_and_escaping(page):
    _select_testpg(page)
    _run_sql(page, "select 'a,b' as x, 'q\"t' as y, null as z")
    with page.expect_download() as dl:
        page.locator("#csvBtn").click()
    d = dl.value
    assert d.suggested_filename == "quarry-testpg.csv"
    content = open(d.path(), encoding="utf-8").read()
    assert content.startswith("\ufeff")                  # Excel-safe BOM
    assert content[1:] == 'x,y,z\n"a,b","q""t",'


def test_json_export_content(page):
    _select_testpg(page)
    _run_sql(page, "select 'a' as x, 2 as n")
    with page.expect_download() as dl:
        page.locator("#jsonBtn").click()
    d = dl.value
    assert d.suggested_filename == "quarry-testpg.json"
    assert json.load(open(d.path(), encoding="utf-8")) == [{"x": "a", "n": 2}]


# ---------------------------------------------------------------------------
# 22. Clipboard: Cmd+C on a selected cell; dblclick-copies short values
# ---------------------------------------------------------------------------

def test_cell_copy_via_keyboard_and_dblclick(page_clip):
    page = page_clip
    _select_testpg(page)
    _run_sql(page, "select 'copyme' as v")
    cell = page.locator('#grid td[data-v="copyme"]')
    cell.click()
    page.keyboard.press("ControlOrMeta+c")
    page.wait_for_selector("#toast", state="visible")
    assert page.evaluate("navigator.clipboard.readText()") == "copyme"
    page.wait_for_selector("#toast", state="hidden")      # ok-toast auto-hides
    cell.dblclick()                                       # short non-JSON value -> copy
    page.wait_for_selector("#toast", state="visible")
    assert page.evaluate(
        "document.querySelector('#toast').style.background").endswith("--ok-bg)")


# ---------------------------------------------------------------------------
# 23. Grid cell type coloring
# ---------------------------------------------------------------------------

def test_cell_type_coloring(page):
    _select_testpg(page)
    _run_sql(page, "select 1 as n, 'a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11' as u,"
                   " '2024-01-02 03:04:05' as ts, true as b, null as z")
    for cls in ("num", "uuid", "ts", "bool", "null"):
        assert page.locator(f"#grid td.{cls}").count() >= 1, cls


# ---------------------------------------------------------------------------
# 24. Sidebar: re-click toggles the table panel
# ---------------------------------------------------------------------------

def test_reclick_connection_toggles_panel(page):
    _select_testpg(page)
    page.locator('.dbrow[data-db="testpg"]').click()
    assert page.locator("#tbl-panel").is_hidden()
    page.locator('.dbrow[data-db="testpg"]').click()
    assert page.locator("#tbl-panel").is_visible()


# ---------------------------------------------------------------------------
# 25. Saved-query param modal: Enter submits, click-out closes
# ---------------------------------------------------------------------------

def test_param_modal_enter_submits_and_clickout_closes(page_saved):
    page = page_saved
    page.wait_for_selector('.qname[data-q="cust-by-id"]')
    page.locator('.qname[data-q="cust-by-id"]').click()
    page.wait_for_selector(".modal input.pf")
    page.locator('.modal input.pf[data-p="id"]').fill("1")
    page.keyboard.press("Enter")                          # Enter submits
    page.wait_for_selector(".modal", state="detached")
    page.wait_for_selector("#grid table tbody tr")
    page.locator('#runBtn').click()   # Re-run explicitly; selecting a fixed tab only restores it.
    page.wait_for_selector(".modal input.pf")
    page.locator(".modal").click(position={"x": 8, "y": 8})   # backdrop click closes
    page.wait_for_selector(".modal", state="detached")


# ---------------------------------------------------------------------------
# 26. Language toggle applies to the whole chrome
# ---------------------------------------------------------------------------

def test_language_toggle_full_chrome(page):
    page.locator(".vg-lang-switch").click()                # -> zh, reloads
    # optional chaining: avoid throwing mid-reload before #runLbl remounts
    # (same CI flake fixed in test_gui_visual.py, issue #94)
    page.wait_for_function("document.querySelector('#runLbl')?.textContent === '运行'")
    assert page.locator("#fmtLbl").inner_text() == "格式化"
    assert page.locator("#histLbl").inner_text() == "历史"
    assert page.locator("#roBadge").count() == 0


# ---------------------------------------------------------------------------
# 27. History modal closes on Escape
# ---------------------------------------------------------------------------

def test_history_modal_escape_closes(page):
    _select_testpg(page)
    _run_sql(page, "select 1 as a")
    page.locator("#histBtn").click()
    page.wait_for_selector(".modal .hitem")
    page.keyboard.press("Escape")
    page.wait_for_selector(".modal", state="detached")


# ---------------------------------------------------------------------------
# 28. Mixed-case table names are quoted when generated
# ---------------------------------------------------------------------------

def test_mixed_case_table_click_is_quoted(page, pg_exec):
    pg_exec('CREATE TABLE "QyCamelZz" (id int); INSERT INTO "QyCamelZz" VALUES (7)')
    try:
        _select_testpg(page)
        page.wait_for_selector('#tbl-panel .tname[data-t="QyCamelZz"]', timeout=20000)
        page.locator('#tbl-panel .tname[data-t="QyCamelZz"]').click()
        page.wait_for_selector('#grid td[data-v="7"]')    # would 400 if unquoted
        assert '"QyCamelZz"' in page.locator("#sql").input_value()
    finally:
        pg_exec('DROP TABLE IF EXISTS "QyCamelZz"')


def test_tab_title_distinguishes_quoted_mixed_case_tables(page, pg_exec):
    pg_exec('CREATE TABLE "QyCamelZz" (id int); CREATE TABLE "QyCamelAa" (id int)')
    try:
        _select_testpg(page)
        page.wait_for_selector('#tbl-panel .tname[data-t="QyCamelZz"]', timeout=20000)
        page.locator('#tbl-panel .tname[data-t="QyCamelZz"]').click()
        page.wait_for_function(
            "document.querySelector('.tab[data-i=\"0\"] .lbl').textContent === 'QyCamelZz'")

        page.locator("#tabAdd").click()                    # inherits testpg@test from tab 0
        page.wait_for_selector('#tbl-panel .tname[data-t="QyCamelAa"]')
        page.locator('#tbl-panel .tname[data-t="QyCamelAa"]').click()
        page.wait_for_function(
            "document.querySelector('.tab[data-i=\"1\"] .lbl').textContent === 'QyCamelAa'")

        title0 = page.locator('.tab[data-i="0"] .lbl').inner_text()
        title1 = page.locator('.tab[data-i="1"] .lbl').inner_text()
        assert title0 != title1
    finally:
        pg_exec('DROP TABLE IF EXISTS "QyCamelZz"; DROP TABLE IF EXISTS "QyCamelAa"')


# ---------------------------------------------------------------------------
# 29. Tabs: per-tab result isolation (grid/status/export follow the active tab)
# ---------------------------------------------------------------------------

def test_tab_switch_isolates_results(page):
    _select_testpg(page)
    _run_sql(page, "select 1 as a")
    page.wait_for_selector('#grid td[data-v="1"]')
    page.locator("#tabAdd").click()                       # new tab: grid must clear
    page.wait_for_selector("#grid .empty")
    assert page.locator("#status").is_hidden()
    _run_sql(page, "select 2 as b")
    page.wait_for_selector('#grid td[data-v="2"]')
    page.locator('.tab[data-i="0"]').click()              # back to tab 1: its result returns
    page.wait_for_selector('#grid td[data-v="1"]')
    assert page.locator('#grid td[data-v="2"]').count() == 0
    with page.expect_download() as dl:                    # export = active tab's data
        page.locator("#csvBtn").click()
    assert "a\n1" in open(dl.value.path(), encoding="utf-8").read()
    page.locator('.tab[data-i="1"]').click()
    page.wait_for_selector('#grid td[data-v="2"]')


# ---------------------------------------------------------------------------
# 30. Tabs: closing a tab never silently loses its SQL
# ---------------------------------------------------------------------------

def test_close_tab_preserves_sql_in_history(page):
    _select_testpg(page)
    _set_sql(page, "select 111 as keepme_inactive")       # tab 1 draft, never run
    page.locator("#tabAdd").click()                       # -> tab 2 active (tab 1 saved)
    page.locator('.tab .x[data-x="0"]').click()           # close INACTIVE tab 1 -> history
    _set_sql(page, "select 222 as keepme_active")         # draft in the remaining tab
    page.locator("#tabAdd").click()                       # new empty tab active
    page.locator('.tab[data-i="0"]').click()              # back to the draft tab
    page.wait_for_function(
        "document.querySelector('#sql').value === 'select 222 as keepme_active'")
    page.locator(".tab.on .x").click()                    # close the ACTIVE draft tab -> history
    page.locator("#histBtn").click()
    page.wait_for_selector(".modal .hitem")
    assert page.locator(".modal .hitem", has_text="keepme_inactive").count() == 1
    assert page.locator(".modal .hitem", has_text="keepme_active").count() == 1


# ---------------------------------------------------------------------------
# 31. Tabs: a tab whose connection vanished unbinds instead of silently rebinding
# ---------------------------------------------------------------------------

def test_stale_tab_connection_unbinds_not_rebinds(page):
    page.evaluate(
        "localStorage.setItem('qy_tabs', JSON.stringify(["
        "{sql:'select 1',db:'testpg',env:null},"
        "{sql:'select 9 as ghost',db:'ghostdb',env:null}]));"
        "localStorage.setItem('qy_ati','1');")
    page.goto(page.url.split("?")[0], wait_until="networkidle")
    page.wait_for_function("document.querySelector('#sql').value === 'select 9 as ghost'")
    txt = page.locator("#qtitle").inner_text()
    assert "No connection" in txt or "未选连接" in txt     # unbound, not rebound
    saved = page.evaluate("JSON.parse(localStorage.getItem('qy_tabs'))")
    assert saved[1]["db"] is None                          # persisted as unbound too


# ---------------------------------------------------------------------------
# 31b. Tabs: every tab's result — not just the active one — survives a reload
# ---------------------------------------------------------------------------

def test_per_tab_results_persist_across_reload(page):
    _select_testpg(page)
    _run_sql(page, "select 1 as a")                       # tab 0 result
    page.wait_for_selector('#grid td[data-v="1"]')
    page.locator("#tabAdd").click()                       # -> tab 1
    _run_sql(page, "select 2 as b")                       # tab 1 result
    page.wait_for_selector('#grid td[data-v="2"]')
    page.reload(wait_until="networkidle")
    page.wait_for_selector('.tab[data-i="1"]')
    page.wait_for_selector('#grid td[data-v="2"]')        # active tab (1) restored
    page.locator('.tab[data-i="0"]').click()              # inactive tab 0's result restored too
    page.wait_for_selector('#grid td[data-v="1"]')
    assert page.locator('#grid td[data-v="2"]').count() == 0
    page.locator('.tab[data-i="1"]').click()
    page.wait_for_selector('#grid td[data-v="2"]')        # still isolated, no cross-tab bleed


# ---------------------------------------------------------------------------
# 31c. Tabs: an in-flight request that lands AFTER the user switched tabs is
#      stored on its own tab — it must never overwrite the now-active tab.
# ---------------------------------------------------------------------------

def test_slow_response_routes_to_origin_tab_not_active(page):
    _select_testpg(page)
    _set_sql(page, "select pg_sleep(1.2), 'slowtab0' as tag")
    page.locator("#runBtn").click()                       # slow query in flight on tab 0
    page.locator("#tabAdd").click()                       # switch to tab 1 while it runs
    page.wait_for_selector("#grid .empty")
    _run_sql(page, "select 'fasttab1' as tag")            # tab 1 gets its own fast result
    page.wait_for_selector('#grid td[data-v="fasttab1"]')
    page.wait_for_timeout(1600)                           # let tab 0's slow response land
    # active tab (1) must still show its own result, never tab 0's slow rows
    assert page.locator('#grid td[data-v="fasttab1"]').count() == 1
    assert page.locator('#grid td[data-v="slowtab0"]').count() == 0
    page.locator('.tab[data-i="0"]').click()              # tab 0 kept its own routed result
    page.wait_for_selector('#grid td[data-v="slowtab0"]')
    assert page.locator('#grid td[data-v="fasttab1"]').count() == 0


# ---------------------------------------------------------------------------
# 31d. Tabs: re-pointing a tab to another connection must not let the old grid
#      be restored under the new connection after a reload.
# ---------------------------------------------------------------------------

def test_result_stays_in_dev_group_after_prod_reload(page_envset):
    page = page_envset
    page.wait_for_selector('.dbrow[data-db="shop"]')
    page.locator('.dbrow[data-db="shop"]').click()
    page.wait_for_selector("#esw .ep")
    _run_sql(page, "select 42 as dev_only")               # result produced on shop@dev
    page.wait_for_selector('#grid td[data-v="42"]')
    page.locator('#esw .ep[data-env="prod"]').click()     # switch to separate prod group
    page.wait_for_selector("#prodBadge")
    assert page.locator("#toast").is_hidden()
    # the persisted result is tagged with its PRODUCING connection (dev), not the
    # tab's current prod connection — so it can't masquerade as prod data
    saved = page.evaluate("JSON.parse(localStorage.getItem('qy_tabres'))")
    assert saved[0]["env"] == "dev"
    page.reload(wait_until="networkidle")
    page.wait_for_selector('.dbrow[data-db="shop"]')
    page.wait_for_timeout(400)
    # tab reloads bound to prod; the dev-tagged result no longer matches, so the
    # grid comes back empty instead of restoring dev rows mislabeled as prod
    assert page.locator('#grid td[data-v="42"]').count() == 0


# ---------------------------------------------------------------------------
# 31e. Upgrade path: the legacy single-result key (qy_result) carries the env it
#      was produced under; after upgrade + reload it must not be restored under a
#      tab that has since been re-pointed to a DIFFERENT env of the same db.
# ---------------------------------------------------------------------------

_LEGACY_RES = ("{columns:[{name:'v',type:'int4'}],rows:[{v:42}],"
               "rowCount:1,elapsedMs:1,engine:'postgres'}")


def _seed_legacy(page, tab_env):
    """Simulate an old version's storage: one tab bound to shop@<tab_env>, a
    single qy_result produced on shop@dev, and NO qy_tabres (the new key)."""
    page.evaluate(
        "([tabEnv])=>{"
        "localStorage.setItem('qy_tabs',JSON.stringify([{id:'t1',sql:'select 42 as v',db:'shop',env:tabEnv}]));"
        "localStorage.setItem('qy_ati','0');"
        "localStorage.removeItem('qy_tabres');"
        f"localStorage.setItem('qy_result',JSON.stringify({{db:'shop',env:'dev',res:{_LEGACY_RES}}}));"
        "}", [tab_env])
    page.reload(wait_until="networkidle")
    page.wait_for_selector('.dbrow[data-db="shop"]')
    page.wait_for_timeout(400)


def test_legacy_qy_result_env_mismatch_not_restored(page_envset):
    page = page_envset
    page.wait_for_selector('.dbrow[data-db="shop"]')
    _seed_legacy(page, "prod")                            # tab is now prod, result was dev
    # the dev-produced result must not be repainted under the prod tab
    assert page.locator('#grid td[data-v="42"]').count() == 0
    assert page.locator("#prodBadge").is_visible()        # tab really is on prod


def test_legacy_qy_result_env_match_restored(page_envset):
    page = page_envset
    page.wait_for_selector('.dbrow[data-db="shop"]')
    _seed_legacy(page, "dev")                             # tab still on dev -> connection matches
    page.wait_for_selector('#grid td[data-v="42"]')       # legacy result correctly restored


# ---------------------------------------------------------------------------
# 31f. Switching environments keeps a pending response on the original tab;
#      it never repaints the destination group and is restored on return.
# ---------------------------------------------------------------------------

def test_inflight_response_returns_to_origin_env_group(page_envset):
    page = page_envset
    page.wait_for_selector('.dbrow[data-db="shop"]')
    page.locator('.dbrow[data-db="shop"]').click()
    page.wait_for_selector("#esw .ep")                    # on shop@dev
    _set_sql(page, "select pg_sleep(1.2), 42 as devval")
    page.locator("#runBtn").click()                       # slow query in flight on shop@dev
    page.wait_for_selector("#grid .spin")
    page.locator('#esw .ep[data-env="prod"]').click()     # separate prod tab (no autorun)
    page.wait_for_selector("#prodBadge")
    assert page.locator("#toast").is_hidden()
    page.wait_for_timeout(1600)                            # let the dev response land
    # the dev rows must never surface under the now-prod tab
    assert page.locator('#grid td[data-v="42"]').count() == 0
    saved = page.evaluate("JSON.parse(localStorage.getItem('qy_tabres'))")
    assert saved[0]["env"] == "dev"
    assert saved[0]["res"]["rows"][0]["devval"] == 42
    page.locator('#esw .ep[data-env="dev"]').click()
    page.wait_for_selector('#grid td[data-v="42"]')


# ---------------------------------------------------------------------------
# 32. Table list: current-table highlight, manual refresh, alt+click insert-only
# ---------------------------------------------------------------------------

def test_table_click_highlights_current_table(page):
    _select_testpg(page)
    page.locator('#tbl-panel .tname[data-t="customers"]').click()
    page.wait_for_selector('#tbl-panel .tname.on[data-t="customers"]')
    page.locator('#tbl-panel .tname[data-t="orders"]').click()
    page.wait_for_selector('#tbl-panel .tname.on[data-t="orders"]')
    assert page.locator("#tbl-panel .tname.on").count() == 1
    _run_sql(page, "select 1 as custom")                  # custom SQL clears the highlight
    assert page.locator("#tbl-panel .tname.on").count() == 0


def test_table_list_manual_refresh(page, pg_exec):
    _select_testpg(page)
    pg_exec("CREATE TABLE qyref_zzz (id int)")
    try:
        assert page.locator('#tbl-panel .tname[data-t="qyref_zzz"]').count() == 0
        _set_sql(page, 'select 123 as keep_draft')
        page.locator('.dbrow.on').hover()
        page.locator(".dbrow.on .treload").click()       # manual fresh fetch
        page.wait_for_selector('#tbl-panel .tname[data-t="qyref_zzz"]', timeout=20000)
        assert page.locator('#tbl-panel').is_visible()
        assert page.locator('#sql').input_value() == 'select 123 as keep_draft'
        assert page.locator('#qtitle').inner_text() == 'testpg'
    finally:
        pg_exec("DROP TABLE IF EXISTS qyref_zzz")


def test_failed_refresh_keeps_cached_tables_and_stops_loading(page):
    _select_testpg(page)
    page.locator('[data-t="customers"]').wait_for()
    page.route('**/api/tables?*', lambda route: route.fulfill(status=503, json={'error': 'List refresh unavailable'}))
    page.locator('.dbrow.on').hover()
    page.locator('.dbrow.on .treload').click()
    page.locator('#tbl-panel [role="status"]').wait_for()
    assert page.locator('[data-t="customers"]').is_visible()
    assert page.locator('#tbl-panel .spin').count() == 0
    assert 'List refresh unavailable' in page.locator('#tbl-panel').inner_text()


def test_table_list_timeout_ends_spinner(page):
    page.add_init_script('''const original = AbortSignal.timeout.bind(AbortSignal);
      AbortSignal.timeout = ms => original(ms === 30000 ? 150 : ms);''')
    page.route('**/api/tables?*', lambda route: None)
    page.reload(wait_until='domcontentloaded')
    page.locator('.dbrow[data-db="testpg"]').click()
    page.wait_for_function("document.querySelector('#tbl-panel')?.textContent.toLowerCase().includes('time')")
    assert page.locator('#tbl-panel .spin').count() == 0


def test_alt_click_inserts_without_running(page):
    _select_testpg(page)
    queries = []
    page.on("request", lambda r: "/api/query" in r.url and queries.append(r.url))
    page.locator('#tbl-panel .tname[data-t="orders"]').click(modifiers=["Alt"])
    page.wait_for_function(
        "document.querySelector('#sql').value.includes('from orders')")
    page.wait_for_timeout(500)
    assert queries == []                                   # inserted, not executed
    assert page.locator("#grid .empty").count() == 1       # grid untouched


def test_non_public_schema_table_is_visible_and_clickable(page, pg_exec):
    pg_exec("DROP SCHEMA IF EXISTS qy_gui_schema CASCADE")
    rc, _, err = pg_exec("CREATE SCHEMA qy_gui_schema")
    assert rc == 0, err
    rc, _, err = pg_exec(
        "CREATE TABLE qy_gui_schema.events (id integer, label text); "
        "INSERT INTO qy_gui_schema.events VALUES (1, 'ready')"
    )
    assert rc == 0, err
    try:
        _select_testpg(page)
        sel = '#tbl-panel .tname[data-t="qy_gui_schema.events"]'
        page.wait_for_selector(sel)
        page.locator(sel).click()
        page.wait_for_selector('#grid td[data-v="ready"]')
        assert page.locator("#sql").input_value() == (
            "select * from qy_gui_schema.events"
        )
        page.locator(sel).dblclick()
        page.wait_for_selector("#structbox .cirow")
        structure = page.locator("#structbox").inner_text()
        assert "id" in structure and "label" in structure
        page.keyboard.press("Escape")
        page.locator("#sql").focus()
        page.keyboard.press("ControlOrMeta+a")
        page.keyboard.type("select qy_gui_schema.events.l")
        page.wait_for_selector(".acbox .acitem .ack-col", timeout=8000)
        assert any("label" in item for item in page.locator(".acbox .acitem").all_inner_texts())
    finally:
        pg_exec("DROP SCHEMA IF EXISTS qy_gui_schema CASCADE")


# ---------------------------------------------------------------------------
# 80/81. connection-info modal: resolved config + live reachability
# ---------------------------------------------------------------------------

def test_conn_info_modal_shows_resolved_config_and_health(page):
    # no connection selected -> the button is hidden
    assert page.locator("#ciBtn").is_hidden()
    _select_testpg(page)
    page.locator("#ciBtn").click()
    page.wait_for_selector(".modal .cirow")
    body = page.locator("#cibody").inner_text()
    assert "testpg" in body and "connections.toml" in body
    # live probe lands as ok against the reachable test database
    page.wait_for_selector(".cihealth.ok")
    # the URL's password slot must be masked. The password itself may be a
    # legitimate substring elsewhere (CI's password doubles as the username and
    # the db-name prefix), so only the `:password@` position proves a leak.
    import re as _re
    m = _re.match(r".*://[^:/@]+:([^@]+)@", TEST_DB_URL)
    if m:
        assert f":{m.group(1)}@" not in body
        assert "••••" in body
    # click outside closes the modal
    page.mouse.click(5, 5)
    assert page.locator(".modal").count() == 0


# ---------------------------------------------------------------------------
# 82-84. connection-info: url copy/eye + local-env action buttons
# ---------------------------------------------------------------------------

LOCAL_ENV_TOML = f"""
[shoploc_dev]
url = "{TEST_DB_URL}"
engine = "postgres"
env = "dev"
db = "shoploc"

[shoploc_local]
url = "{TEST_DB_URL}"
engine = "postgres"
env = "local"
db = "shoploc"
"""


@pytest.fixture()
def page_localenv(_pw_browser, tmp_path):
    """A page whose workspace has an env-set WITH a local member."""
    with _running_gui(tmp_path, extra_conn=LOCAL_ENV_TOML) as url:
        ctx, pg = _mk_page(_pw_browser, url)
        try:
            yield pg
        finally:
            ctx.close()


def test_conn_info_url_eye_toggles_and_copy_copies_real_url(page_clip):
    page = page_clip
    _select_testpg(page)
    page.locator("#ciBtn").click()
    page.wait_for_selector("#ciurl")
    # eye toggles between masked and revealed (and back)
    page.locator("#ciEye").click()
    page.wait_for_selector('#ciEye .ti-eye-off', state="attached")
    assert "••••" not in page.locator("#ciurl").inner_text()
    page.locator("#ciEye").click()
    page.wait_for_selector('#ciEye .ti-eye', state="attached")
    # copy puts the REAL url (usable in a service env file) on the clipboard
    page.locator("#ciCopy").click()
    page.wait_for_selector("#toast", state="visible")
    assert page.evaluate("navigator.clipboard.readText()") == TEST_DB_URL


def test_conn_info_offers_create_local_when_set_has_none(page):
    _select_testpg(page)
    page.locator("#ciBtn").click()
    page.wait_for_selector(".modal .cirow")
    assert page.locator("#ciUp").is_visible()      # no local member -> offer to create
    assert page.locator("#ciSync").count() == 0


def test_conn_info_offers_sync_on_local_env(page_localenv):
    page = page_localenv
    page.locator('.dbrow[data-db="shoploc"]').click()
    page.wait_for_selector("#esw .ep")
    page.locator('#esw .ep[data-env="local"]').click()
    page.wait_for_selector("#tbl-panel")
    page.locator("#ciBtn").click()
    page.wait_for_selector(".modal .cirow")
    assert page.locator("#ciSync").is_visible()    # on the local env -> offer sync
    assert page.locator("#ciUp").count() == 0


# ---------------------------------------------------------------------------
# 87. header: workspace manager — add/remove config.toml-registered
# workspaces (issue #15; the list used to be display-only)
# ---------------------------------------------------------------------------

def test_workspace_manager_add_and_remove(page, tmp_path, monkeypatch):
    monkeypatch.setenv("QUARRY_CONFIG", str(tmp_path / "config.toml"))
    page.locator("#wsBtn").click()
    page.wait_for_selector(".modal .wsadd")
    assert "No workspaces registered" in page.locator("#wsbody").inner_text()

    other_ws = str(tmp_path / "other_ws")  # never created on disk on purpose
    page.fill("#wsInput", other_ws)
    page.locator("#wsAddBtn").click()
    page.wait_for_selector(".wsrow")
    row = page.locator(".wslist").inner_text()
    assert other_ws in row
    assert "directory not found" in row  # missing dir is flagged, not hidden

    page.once("dialog", lambda d: d.accept())
    page.locator(".wsdel").click()
    page.wait_for_selector(".wsrow", state="detached")
    assert "No workspaces registered" in page.locator("#wsbody").inner_text()

    # click outside closes the modal, same as every other modal in the GUI
    page.mouse.click(5, 5)
    assert page.locator(".modal").count() == 0


def test_workspace_manager_shows_proxy_status_per_workspace(_pw_browser, tmp_path, monkeypatch):
    with _isolated_indicator_page(_pw_browser, tmp_path, monkeypatch) as page:
        """The manager presents the proxy state returned by its backend DTO."""
        _route_workspace_proxy_state(page, enabled=True, discovered=True)
        other_ws = tmp_path / "other_ws"
        other_ws.mkdir()
        (other_ws / "connections.toml").write_text('[k]\nurl = "postgresql://x/y"\n', encoding="utf-8")
        page.locator("#wsBtn").click()
        page.wait_for_selector(".modal .wsadd")
        page.fill("#wsInput", str(other_ws))
        page.locator("#wsAddBtn").click()
        page.wait_for_selector(f'.wsrow:has-text("{other_ws.name}")')
        status = page.locator('[data-testid="ws-proxy-status"]').first
        assert "127.0.0.1:6152" in status.inner_text()



def test_workspace_manager_shows_proxy_off_when_toggle_disabled(_pw_browser, tmp_path, monkeypatch):
    with _isolated_indicator_page(_pw_browser, tmp_path, monkeypatch) as page:
        _route_workspace_proxy_state(page, enabled=False, discovered=True)
        other_ws = tmp_path / "other_ws"
        other_ws.mkdir()
        (other_ws / "connections.toml").write_text('[k]\nurl = "postgresql://x/y"\n', encoding="utf-8")
        page.locator("#wsBtn").click()
        page.wait_for_selector(".modal .wsadd")
        page.fill("#wsInput", str(other_ws))
        page.locator("#wsAddBtn").click()
        page.wait_for_selector(f'.wsrow:has-text("{other_ws.name}")')
        assert "off" in page.locator('[data-testid="ws-proxy-status"]').first.inner_text().lower()



def test_workspace_manager_remove_unbinds_active_connection_immediately(_pw_browser, tmp_path, monkeypatch):
    """Mutate real backend configuration without an explicit workspace pin."""
    import sqlite3
    monkeypatch.setenv("QUARRY_CONFIG", str(tmp_path / "config.toml"))
    extra_ws = tmp_path / "extra_ws"
    extra_ws.mkdir()
    with sqlite3.connect(extra_ws / "extra.db") as database:
        database.execute("CREATE TABLE entries (id INTEGER PRIMARY KEY)")
    (extra_ws / "connections.toml").write_text('[extra_db]\nurl = "sqlite:///extra.db"\nengine = "sqlite"\n', encoding="utf-8")
    with _running_gui(tmp_path, registered_workspaces=[str(tmp_path)]) as base:
        ctx, page = _mk_page(_pw_browser, base)
        try:
            page.locator("#wsBtn").click()
            page.wait_for_selector(".modal .wsadd")
            page.fill("#wsInput", str(extra_ws))
            page.locator("#wsAddBtn").click()
            page.wait_for_selector(f'.wsrow:has-text("{extra_ws.name}")')
            page.mouse.click(5, 5)
            page.wait_for_selector(".modal", state="detached")
            page.wait_for_selector('.dbrow[data-db="extra_db"]')
            page.locator('.dbrow[data-db="extra_db"]').click()
            page.wait_for_function("document.querySelector('#qtitle').innerText === 'extra_db'")
            page.locator("#wsBtn").click()
            page.wait_for_selector(".wsrow")
            page.once("dialog", lambda dialog: dialog.accept())
            page.locator(f'.wsdel[data-dir="{extra_ws}"]').click()
            page.wait_for_selector(f'.wsrow:has-text("{extra_ws.name}")', state="detached")
            page.wait_for_function("/No connection|未选连接/.test(document.querySelector('#qtitle').innerText)")
            # The removal must reach the real server, not only the modal state.
            groups = page.request.get(base + "/api/connections").json()["groups"]
            assert not any(item["db"] == "extra_db" for group in groups for item in group["items"])
            assert not page._console_errors
        finally:
            ctx.close()



def test_header_keepalive_badge_and_toggle(_pw_browser, tmp_path, monkeypatch):
    with _isolated_indicator_page(_pw_browser, tmp_path, monkeypatch) as page:
        """Exercise the UI against controlled HTTP keep-alive state for both backends."""
        state = {"running": False}
        calls = []
        _route_keepalive_state(page, state, calls)
        page.reload(wait_until="networkidle")
        page.wait_for_selector("#kaBadge")
        assert "down" in page.locator("#kaBadge").inner_text().lower() or "离线" in page.locator("#kaBadge").inner_text()
        from playwright.sync_api import expect
        badge = page.locator("#kaBadge")
        assert page.locator("#kaBtn").count() == 0
        assert badge.evaluate("element => element.tagName") == "BUTTON"
        expect(badge).to_have_attribute("aria-pressed", "false")
        badge.click()
        expect(badge).to_have_attribute("aria-pressed", "true")
        assert "up" in badge.inner_text().lower() or "在线" in badge.inner_text()
        assert badge.get_attribute("title") == badge.get_attribute("aria-label")
        badge.focus()
        badge.press("Enter")
        expect(badge).to_have_attribute("aria-pressed", "false")
        badge.press("Space")
        expect(badge).to_have_attribute("aria-pressed", "true")
        assert [path for method, path in calls if method == "POST"] == ["/api/keepalive/up", "/api/keepalive/down", "/api/keepalive/up"]



def test_header_keepalive_badge_tracks_background_state(_pw_browser, tmp_path, monkeypatch):
    with _isolated_indicator_page(_pw_browser, tmp_path, monkeypatch) as page:
        state = {"running": True, "mode": "up"}
        _route_keepalive_state(page, state)
        page.reload(wait_until="networkidle")
        page.wait_for_selector("#kaBadge")
        assert "up" in page.locator("#kaBadge").inner_text().lower() or "在线" in page.locator("#kaBadge").inner_text()
        state["mode"] = "reconnecting"
        page.wait_for_function(
            """() => {
              const text = (document.querySelector('#kaBadge')?.textContent || '').toLowerCase();
              return text.includes('reconnecting') || text.includes('重连');
            }""", timeout=7000)



# ---------------------------------------------------------------------------
# 88-91. Tabs: rename / drag-reorder / middle-click close / keyboard shortcut
# (issue #16 — formerly a "Design gaps" backlog item)
# ---------------------------------------------------------------------------

def _drag_tab(page, from_i, to_i):
    """Dispatch real dragstart/dragover/drop DOM events between two tabs, the
    same sequence a mouse drag produces, so this exercises the production
    ondragstart/ondragover/ondrop handlers rather than calling an internal fn."""
    page.evaluate(
        """([from, to]) => {
            const src = document.querySelector(`#tabs .tab[data-i="${from}"]`);
            const dst = document.querySelector(`#tabs .tab[data-i="${to}"]`);
            const dt = new DataTransfer();
            src.dispatchEvent(new DragEvent('dragstart', {bubbles: true, dataTransfer: dt}));
            dst.dispatchEvent(new DragEvent('dragover', {bubbles: true, dataTransfer: dt}));
            dst.dispatchEvent(new DragEvent('drop', {bubbles: true, dataTransfer: dt}));
            src.dispatchEvent(new DragEvent('dragend', {bubbles: true, dataTransfer: dt}));
        }""",
        [from_i, to_i],
    )


def test_tab_rename_persists_and_empty_reverts(page):
    _select_testpg(page)
    tab0 = page.locator('.tab[data-i="0"]')
    auto_title = tab0.locator(".lbl").inner_text()          # db(@env) auto title, e.g. "testpg@test"

    tab0.dblclick()
    page.locator('.tab[data-i="0"] input.rn').wait_for()
    page.fill('.tab[data-i="0"] input.rn', "scratch title")
    page.keyboard.press("Escape")                          # Escape discards the edit
    assert tab0.locator(".lbl").inner_text() == auto_title

    tab0.dblclick()
    page.fill('.tab[data-i="0"] input.rn', "blur title")
    page.locator("#sql").click()                            # blur (no Enter) must also commit
    page.wait_for_function(
        "document.querySelector('.tab[data-i=\"0\"] .lbl').textContent === 'blur title'")
    saved = page.evaluate("JSON.parse(localStorage.getItem('qy_tabs'))")
    assert saved[0]["title"] == "blur title"

    tab0.dblclick()
    page.fill('.tab[data-i="0"] input.rn', "scratch title")
    page.keyboard.press("Enter")                            # Enter commits
    page.wait_for_function(
        "document.querySelector('.tab[data-i=\"0\"] .lbl').textContent === 'scratch title'")
    saved = page.evaluate("JSON.parse(localStorage.getItem('qy_tabs'))")
    assert saved[0]["title"] == "scratch title"

    page.reload(wait_until="networkidle")                   # the custom title survives a reload
    page.wait_for_selector('.tab[data-i="0"] .lbl')
    assert page.locator('.tab[data-i="0"] .lbl').inner_text() == "scratch title"

    page.locator('.tab[data-i="0"]').dblclick()
    page.fill('.tab[data-i="0"] input.rn', "")               # empty name -> revert to auto title
    page.keyboard.press("Enter")
    page.wait_for_function(
        f"document.querySelector('.tab[data-i=\"0\"] .lbl').textContent === {auto_title!r}")


def test_tab_drag_reorder_moves_active_tab(page):
    _select_testpg(page)
    _run_sql(page, "select 1 as a")                          # tab 0: own result
    page.locator("#tabAdd").click()
    _run_sql(page, "select 2 as b")                          # tab 1: own result
    page.locator("#tabAdd").click()
    _run_sql(page, "select 3 as c")                          # tab 2 (active): own result
    page.wait_for_function("document.querySelectorAll('#tabs .tab[data-i]').length === 3")

    _drag_tab(page, 2, 0)                                    # drag the active tab to the front
    page.wait_for_function("document.querySelector('#sql').value === 'select 3 as c'")
    assert page.locator(".tab.on").get_attribute("data-i") == "0"   # follows by id, not old index
    order = page.evaluate("JSON.parse(localStorage.getItem('qy_tabs')).map(t => t.sql)")
    assert order == ["select 3 as c", "select 1 as a", "select 2 as b"]

    # the moved tab's OWN result travels with it — grid/export must not be index-shifted
    page.wait_for_selector('#grid td[data-v="3"]')
    with page.expect_download() as dl:
        page.locator("#csvBtn").click()
    assert "c\n3" in open(dl.value.path(), encoding="utf-8").read()
    # every other tab still shows its own result at its new index, never a shifted one
    page.locator('.tab[data-i="1"]').click()
    page.wait_for_selector('#grid td[data-v="1"]')
    page.locator('.tab[data-i="2"]').click()
    page.wait_for_selector('#grid td[data-v="2"]')
    page.locator('.tab[data-i="0"]').click()                # back to the moved tab before reloading
    page.wait_for_selector('#grid td[data-v="3"]')

    # TABRES (qy_tabres) was reordered in step with TABS, so this also survives a reload
    page.reload(wait_until="networkidle")
    page.wait_for_selector('.tab[data-i="0"]')
    page.wait_for_selector('#grid td[data-v="3"]')
    page.locator('.tab[data-i="1"]').click()
    page.wait_for_selector('#grid td[data-v="1"]')
    page.locator('.tab[data-i="2"]').click()
    page.wait_for_selector('#grid td[data-v="2"]')


def test_tab_middle_click_closes(page):
    _select_testpg(page)
    page.locator("#tabAdd").click()
    page.wait_for_function("document.querySelectorAll('#tabs .tab[data-i]').length === 2")
    page.locator('.tab[data-i="0"]').click(button="middle")
    page.wait_for_function("document.querySelectorAll('#tabs .tab[data-i]').length === 1")
    # the last remaining tab closes too, leaving the empty workbench
    page.locator('.tab[data-i="0"]').click(button="middle")
    page.wait_for_selector("#queryEmptyState")
    assert page.locator(".tab[data-i]").count() == 0


def test_tab_keyboard_shortcut_closes_active_tab(page):
    _select_testpg(page)
    page.locator("#tabAdd").click()
    page.wait_for_function("document.querySelectorAll('#tabs .tab[data-i]').length === 2")
    page.keyboard.press("Control+Shift+W")
    page.wait_for_function("document.querySelectorAll('#tabs .tab[data-i]').length === 1")
    # closing the last remaining tab via the shortcut leaves the empty workbench
    page.keyboard.press("Control+Shift+W")
    page.wait_for_selector("#queryEmptyState")
    assert page.locator(".tab[data-i]").count() == 0


# ---------------------------------------------------------------------------
# 94. Query deep link: copy/open, auto-run, tab reuse, invalid target guard
# ---------------------------------------------------------------------------

def _capture_query_requests(page):
    requests = []
    page.on('request', lambda request: requests.append({
        'path': urlparse(request.url).path, 'body': request.post_data_json,
    }) if request.method == 'POST' and
        urlparse(request.url).path in ('/api/query', '/api/run') else None)
    return requests


def _auto_run_preference_key(page, db, env, production):
    groups = page.request.get(page.url.split('/quarry/')[0] + '/api/connections').json()['groups']
    group = next(group for group in groups if any(item['db'] == db for item in group['items']))
    return json.dumps([group.get('ws'), db, env, production], separators=(',', ':'))


def _assert_run_mode(page, enabled):
    assert page.locator('#runModeBtn').inner_text().strip() == ('Auto' if enabled else 'Manual')


def _choose_run_mode(page, enabled):
    button = page.locator('#runModeBtn')
    assert button.get_attribute('aria-haspopup') == 'menu'
    button.click()
    assert button.get_attribute('aria-expanded') == 'true'
    option = page.locator('#runModeAuto' if enabled else '#runModeManual')
    assert option.get_attribute('role') == 'menuitemradio'
    option.click()
    assert button.get_attribute('aria-expanded') == 'false'
    assert page.locator('#runModeMenu').count() == 0
    _assert_run_mode(page, enabled)


@pytest.mark.parametrize(('lang', 'manual', 'auto'), [('en', 'Manual', 'Auto'), ('zh', '手动', '自动')])
def test_run_mode_menu_keyboard_dismissal_and_selection_never_execute(page, lang, manual, auto):
    _select_testpg(page)
    if lang == 'zh':
        page.locator('.vg-lang-switch').click()
        page.wait_for_function('''() => document.querySelector('#runLbl')?.textContent === '运行'
            && document.querySelector('#sql') && !document.querySelector('#runModeBtn')?.disabled''')
    _run_sql(page, 'select 1 as previous_result')
    page.locator('#grid td[data-v="1"]').click()
    assert page.locator('#grid td.sel').count() == 1
    _set_sql(page, 'select 42 as mode_menu_draft')
    requests = _capture_query_requests(page)
    button = page.locator('#runModeBtn')
    assert button.inner_text().strip() == auto
    assert button.get_attribute('aria-haspopup') == 'menu'
    assert button.get_attribute('aria-expanded') == 'false'
    button.focus()
    page.keyboard.press('Enter')
    assert button.get_attribute('aria-expanded') == 'true'
    assert page.locator('.modal').count() == 0
    assert page.locator('#grid td.sel[data-v="1"]').count() == 1
    assert page.locator('#runModeMenu').get_attribute('role') == 'menu'
    assert page.locator('#runModeManual').get_attribute('role') == 'menuitemradio'
    assert page.locator('#runModeManual').get_attribute('aria-checked') == 'false'
    assert page.locator('#runModeAuto').get_attribute('aria-checked') == 'true'
    page.keyboard.press('Home')
    assert page.locator('#runModeManual').evaluate('el => el === document.activeElement')
    page.keyboard.press('End')
    assert page.locator('#runModeAuto').evaluate('el => el === document.activeElement')
    page.keyboard.press('Escape')
    assert page.locator('#runModeMenu').count() == 0
    assert button.get_attribute('aria-expanded') == 'false'
    assert button.evaluate('el => el === document.activeElement')

    page.keyboard.press('Enter')
    page.locator('#runModeAuto').focus()
    page.keyboard.press('ArrowUp')
    assert page.locator('#runModeManual').evaluate('el => el === document.activeElement')
    page.keyboard.press('Enter')
    assert page.locator('#runModeMenu').count() == 0
    assert button.inner_text().strip() == manual
    button.click()
    assert page.locator('#runModeManual').get_attribute('aria-checked') == 'true'
    assert page.locator('#runModeAuto').get_attribute('aria-checked') == 'false'
    page.locator('#runModeManual').focus()
    page.keyboard.press('ArrowDown')
    assert page.locator('#runModeAuto').evaluate('el => el === document.activeElement')
    page.keyboard.press('Enter')
    assert button.inner_text().strip() == auto
    assert button.get_attribute('aria-expanded') == 'false'

    button.click()
    page.locator('#sql').click()
    assert page.locator('#runModeMenu').count() == 0
    assert button.get_attribute('aria-expanded') == 'false'
    assert page.locator('#sql').evaluate('el => el === document.activeElement')
    button.click()
    page.keyboard.press('Tab')
    assert page.locator('#runModeMenu').count() == 0
    assert button.get_attribute('aria-expanded') == 'false'
    assert page.locator('#fmtBtn').evaluate('el => el === document.activeElement')
    assert page.locator('#sql').input_value() == 'select 42 as mode_menu_draft'
    page.wait_for_timeout(200)
    assert requests == []
    assert page.locator('.modal').count() == 0
    assert page.locator('#grid td.sel[data-v="1"]').count() == 1
    page.locator('#runBtn').focus()
    page.keyboard.press('Enter')
    page.wait_for_selector('#grid td[data-v="42"]')
    assert len(requests) == 1 and requests[0]['body']['sql'] == 'select 42 as mode_menu_draft'
    assert page.locator('.modal').count() == 0
    button.focus()
    page.keyboard.press('Control+Shift+W')
    page.wait_for_selector('#queryEmptyState')
    assert page.locator('#runModeMenu').count() == 0
    assert len(requests) == 1


def test_run_mode_menu_closes_when_connection_or_tab_context_changes(page_envset):
    page = page_envset
    page.locator('.dbrow[data-db="shop"]').click()
    _choose_run_mode(page, False)
    _set_sql(page, 'select 42 as context_change_draft')
    requests = _capture_query_requests(page)
    page.locator('#runModeBtn').click()
    page.locator('#esw .ep[data-env="prod"]').click()
    assert page.locator('#runModeMenu').count() == 0
    assert page.locator('#runModeBtn').get_attribute('aria-expanded') == 'false'
    _assert_run_mode(page, False)
    page.locator('#runModeBtn').click()
    page.locator('#tabAdd').click()
    assert page.locator('#runModeMenu').count() == 0
    assert page.locator('#runModeBtn').get_attribute('aria-expanded') == 'false'
    page.locator('#runModeBtn').click()
    page.locator('#tabs .tab[data-i]').first.click()
    assert page.locator('#runModeMenu').count() == 0
    page.wait_for_timeout(200)
    assert requests == []


def test_auto_run_mode_controls_new_and_reused_table_previews(page):
    _select_testpg(page)
    _assert_run_mode(page, True)
    requests = _capture_query_requests(page)
    _choose_run_mode(page, False)
    for table in ('customers', 'orders', 'customers'):
        page.locator(f'#tbl-panel .tname[data-t="{table}"]').click()
        assert page.locator('#sql').input_value() == f'select * from {table}'
    page.wait_for_timeout(200)
    assert requests == []
    assert page.locator('#tabs .tab[data-i]').count() == 2
    assert page.locator('#grid table').count() == 0

    # Explicit keyboard Run still works while automatic execution is disabled.
    page.locator('#sql').focus()
    page.keyboard.press('ControlOrMeta+Enter')
    page.wait_for_selector('#grid table tbody tr')
    assert len(requests) == 1
    assert requests[0]['body']['sql'] == 'select * from customers'
    _set_sql(page, 'select 17 as unsent_draft')
    _choose_run_mode(page, True)
    _set_sql(page, 'select 18 as still_unsent_draft')
    page.wait_for_timeout(200)
    assert len(requests) == 1  # Neither choosing Auto nor typing executes SQL.
    page.locator('#tbl-panel .tname[data-t="orders"]').click()
    page.wait_for_selector('#grid table tbody tr')
    assert len(requests) == 2
    assert requests[-1]['body']['sql'] == 'select * from orders'
    assert page.locator('#tabs .tab[data-i]').count() == 2


def test_auto_run_preferences_follow_connection_environment_and_reload(page_explicit_production):
    page = page_explicit_production
    _select_testpg(page)
    _choose_run_mode(page, False)
    page.locator('.dbrow[data-db="shop"]').click()
    _assert_run_mode(page, True)
    _choose_run_mode(page, False)
    _set_sql(page, 'select 42 as environment_preference')
    requests = _capture_query_requests(page)

    # Explicit production metadata matters: jp starts off even though its name is not prod.
    page.locator('#esw .ep[data-env="jp"]').click()
    _assert_run_mode(page, False)
    assert page.locator('#sql').input_value() == 'select 42 as environment_preference'
    _choose_run_mode(page, True)
    page.wait_for_timeout(200)
    assert requests == []
    page.locator('#esw .ep[data-env="dev"]').click()
    _assert_run_mode(page, False)
    page.wait_for_timeout(200)
    assert requests == []
    page.locator('#esw .ep[data-env="jp"]').click()
    page.wait_for_selector('#grid td[data-v="42"]')
    assert len(requests) == 1 and requests[0]['body']['env'] == 'jp'

    preferences = page.evaluate('JSON.parse(localStorage.qy_auto_run)')
    for db, env, production, enabled in (
        ('testpg', 'test', False, False), ('shop', 'dev', False, False),
        ('shop', 'jp', True, True),
    ):
        assert preferences[_auto_run_preference_key(page, db, env, production)] is enabled
    page.reload(wait_until='networkidle')
    _assert_run_mode(page, True)
    assert len(requests) == 1
    page.locator('#esw .ep[data-env="dev"]').click()
    _assert_run_mode(page, False)
    _select_testpg(page)
    _assert_run_mode(page, False)
    page.locator('.dbrow[data-db="shop"]').click()
    _assert_run_mode(page, False)
    page.locator('#esw .ep[data-env="prod"]').click()
    _assert_run_mode(page, True)  # This environment is not production.
    page.wait_for_selector('#grid td[data-v="42"]')
    assert len(requests) == 2 and requests[-1]['body']['env'] == 'prod'


@pytest.mark.parametrize(('db', 'env', 'preference'), [
    ('testpg', 'test', False), ('shop', 'prod', None), ('shop', 'prod', True),
])
def test_query_deeplink_respects_auto_run_preference_and_production_default(page_envset, db, env, preference):
    page = page_envset
    if preference is not None:
        key = _auto_run_preference_key(page, db, env, db == 'shop')
        page.evaluate('([key, enabled]) => localStorage.setItem("qy_auto_run", JSON.stringify({[key]: enabled}))',
                      [key, preference])
    requests = _capture_query_requests(page)
    sql = 'select 42 as shared_auto_run'
    base = page.url.split('/quarry/')[0]
    page.goto(f'{base}/quarry/?{urlencode({"db": db, "env": env, "sql": sql})}', wait_until='networkidle')
    assert page.locator('#sql').input_value() == sql
    _assert_run_mode(page, preference is True)
    if preference is True:
        page.wait_for_selector('#grid td[data-v="42"]')
        assert len(requests) == 1 and requests[0]['body']['env'] == env
    else:
        assert requests == []
        assert page.locator('#grid table').count() == 0


def test_auto_run_saved_query_off_allows_manual_run_and_on_runs_new_query(page_noparam):
    page = page_noparam
    _select_testpg(page)
    _choose_run_mode(page, False)
    requests = _capture_query_requests(page)
    page.locator('.query-index-children [data-q="all-cust"]').click()
    assert page.locator('#sql').get_attribute('readonly') is not None
    page.wait_for_timeout(200)
    assert requests == []
    page.locator('#runBtn').click()
    page.wait_for_selector('#grid table tbody tr')
    assert len(requests) == 1 and requests[0]['path'] == '/api/run'
    assert page.locator('#grid tbody tr').count() == 3
    _choose_run_mode(page, True)
    page.wait_for_timeout(200)
    assert len(requests) == 1
    # Reopening the same saved query after closing its tab creates a fresh run.
    page.locator('#tabs .tab.on .x').click()
    page.locator('.query-index-children [data-q="all-cust"]').click()
    page.wait_for_selector('#grid table tbody tr')
    assert len(requests) == 2 and requests[-1]['path'] == '/api/run'


@pytest.mark.parametrize('action', ['mode', 'type'])
def test_auto_run_preference_or_edit_cancels_navigation_waiting_for_tables(page_explicit_production, action):
    page = page_explicit_production
    page.locator('.dbrow[data-db="shop"]').click()
    page.locator('#tbl-panel .tname[data-t="customers"]').wait_for()
    _set_sql(page, 'select 42 as delayed_navigation')
    requests = _capture_query_requests(page)
    pending = []
    page.route('**/api/tables?*', lambda route: pending.append(route))
    page.locator('#esw .ep[data-env="prod"]').click()
    page.wait_for_timeout(100)
    assert pending
    _assert_run_mode(page, True)
    if action == 'mode':
        _choose_run_mode(page, False)
        _choose_run_mode(page, True)
    else:
        _set_sql(page, 'select 43 as edited_during_navigation')
    for route in pending:
        route.fulfill(json={'engine': 'postgres', 'tables': ['customers', 'orders'], 'capped': False})
    page.locator('#tbl-panel .tname[data-t="customers"]').wait_for()
    page.wait_for_timeout(200)
    assert requests == []
    expected = 'select 42 as delayed_navigation' if action == 'mode' else 'select 43 as edited_during_navigation'
    assert page.locator('#sql').input_value() == expected
    page.locator('#tbl-panel .tname[data-t="customers"]').click()
    page.wait_for_selector('#grid table tbody tr')
    assert len(requests) == 1 and requests[0]['body']['env'] == 'prod'


def test_auto_run_is_disabled_when_production_metadata_is_unknown(page):
    def omit_production(route):
        response = route.fetch()
        data = response.json()
        for group in data['groups']:
            for item in group['items']:
                for env in item['envs']:
                    env.pop('production', None)
        route.fulfill(response=response, json=data)

    page.route('**/api/connections', omit_production)
    page.reload(wait_until='networkidle')
    _select_testpg(page)
    assert page.locator('#runModeBtn').is_disabled()
    _assert_run_mode(page, False)
    requests = _capture_query_requests(page)
    page.locator('#tbl-panel .tname[data-t="customers"]').click()
    page.wait_for_timeout(200)
    assert requests == []
    page.locator('#runBtn').click()
    page.wait_for_selector('#grid table tbody tr')
    assert len(requests) == 1


@pytest.mark.parametrize('change', ['production', 'workspace'])
def test_auto_run_opt_in_does_not_cross_connection_identity_change(page_envset, change):
    page = page_envset
    if change == 'production':
        _select_testpg(page)
        _choose_run_mode(page, False)  # Persist an explicit nonproduction opt-in.
    else:
        page.locator('.dbrow[data-db="shop"]').click()
        page.locator('#esw .ep[data-env="prod"]').click()
    _choose_run_mode(page, True)
    requests = _capture_query_requests(page)

    def changed_connection(route):
        response = route.fetch()
        data = response.json()
        for group in data['groups']:
            if change == 'workspace':
                group['ws'] = '/replacement-workspace'
            for item in group['items']:
                if change == 'production' and item['db'] == 'testpg':
                    for env in item['envs']:
                        env['production'] = True
        route.fulfill(response=response, json=data)

    page.route('**/api/connections', changed_connection)
    page.reload(wait_until='networkidle')
    if change == 'production':
        # A restored tab already selects testpg; its first row click only collapses the panel.
        page.locator('#prodBadge').wait_for()
    else:
        page.locator('.dbrow[data-db="shop"]').click()
        page.locator('#esw .ep[data-env="prod"]').click()
    _assert_run_mode(page, False)
    page.locator('#tbl-panel .tname[data-t="customers"]').click()
    page.wait_for_timeout(200)
    assert requests == []


def test_copy_query_link_copies_db_env_sql(page_clip):
    page = page_clip
    _select_testpg(page)
    sql = "select '中文' as note\nfrom customers where id = 1"
    _set_sql(page, sql)
    page.locator("#linkBtn").click()
    page.wait_for_selector("#toast", state="visible")
    copied = page.evaluate("navigator.clipboard.readText()")
    qs = parse_qs(urlparse(copied).query)
    assert qs["db"] == ["testpg"]
    assert qs["env"] == ["test"]
    assert qs["sql"] == [sql]


def test_query_deeplink_opens_existing_tab_and_autoruns(page):
    sql = "select 42 as shared_link_row"
    qs = urlencode({"db": "testpg", "env": "test", "sql": sql})
    base = page.url.split("/quarry/")[0]
    page.evaluate(
        """([seedSql]) => {
            localStorage.setItem("qy_tabs", JSON.stringify([
              { id: "t9", sql: seedSql, db: "testpg", env: "test" }
            ]));
            localStorage.setItem("qy_ati", "0");
            localStorage.removeItem("qy_tabres");
        }""",
        [sql],
    )
    page.goto(f"{base}/quarry/?{qs}", wait_until="networkidle")
    page.wait_for_selector('#grid td[data-v="42"]')
    assert page.locator(".tab[data-i]").count() == 1
    assert page.locator("#sql").input_value() == sql


def test_table_click_opens_new_tab_without_overwrite(page):
    _select_testpg(page)
    page.locator('#tbl-panel .tname[data-t="customers"]').click()
    page.wait_for_selector("#grid table tbody tr")
    page.locator('#tbl-panel .tname[data-t="orders"]').click()
    page.wait_for_function(
        "document.querySelector('#sql').value === 'select * from orders'")
    assert page.locator(".tab[data-i]").count() == 2
    page.locator('.tab[data-i="0"]').click()
    page.wait_for_function(
        "document.querySelector('#sql').value === 'select * from customers'")


def test_table_click_reuses_same_table_preview_tab(page):
    _select_testpg(page)
    page.locator('#tbl-panel .tname[data-t="customers"]').click()
    page.wait_for_selector("#grid table tbody tr")
    page.locator('#tbl-panel .tname[data-t="orders"]').click()
    page.wait_for_function(
        "document.querySelector('#sql').value === 'select * from orders'")
    page.locator('#tbl-panel .tname[data-t="customers"]').click()
    page.wait_for_function(
        "document.querySelector('#sql').value === 'select * from customers'")
    assert page.locator(".tab[data-i]").count() == 2


def test_selection_updates_url_and_title(page):
    _select_testpg(page)
    page.wait_for_function(
        "() => new URL(location.href).searchParams.get('db') === 'testpg'")
    page.locator('#tbl-panel .tname[data-t="customers"]').click()
    page.wait_for_selector("#grid table tbody tr")
    page.wait_for_function(
        """() => {
            const q = new URL(location.href).searchParams;
            return q.get('db') === 'testpg' && q.get('table') === 'customers';
        }""")
    assert "customers" in page.title()
    assert "testpg" in page.title()


def test_focus_url_opens_new_tab_when_active_tab_has_sql(page):
    queries = []
    page.on("request", lambda r: "/api/query" in r.url and queries.append(r.url))
    draft = "select 123 as draft_marker"
    page.evaluate(
        """([sql]) => {
            localStorage.setItem("qy_tabs", JSON.stringify([
              { id: "t1", sql, db: "testpg", env: "test" }
            ]));
            localStorage.setItem("qy_ati", "0");
            localStorage.removeItem("qy_tabres");
        }""",
        [draft],
    )
    base = page.url.split("/quarry/")[0]
    page.goto(f"{base}/quarry/?db=testpg&env=test&table=customers", wait_until="networkidle")
    page.wait_for_function(
        "document.querySelector('#sql').value === 'select * from customers'")
    assert page.locator(".tab[data-i]").count() == 2
    page.locator('.tab[data-i="0"]').click()
    page.wait_for_function(
        "document.querySelector('#sql').value.includes('draft_marker')")
    page.wait_for_timeout(400)
    assert queries == []


def test_handwritten_schema_sql_keeps_schema_in_focus_url(page):
    _select_testpg(page)
    _set_sql(page, "select * from qy_gui_schema.events")
    page.wait_for_function(
        """() => new URL(location.href).searchParams.get('table')
            === 'qy_gui_schema.events'""")
    assert "qy_gui_schema.events" in page.title()


def test_focus_url_restores_selection_without_autorun(page):
    queries = []
    page.on("request", lambda r: "/api/query" in r.url and queries.append(r.url))
    base = page.url.split("/quarry/")[0]
    page.evaluate(
        """() => {
            localStorage.removeItem("qy_tabs");
            localStorage.removeItem("qy_ati");
            localStorage.removeItem("qy_tabres");
        }"""
    )
    page.goto(f"{base}/quarry/?db=testpg&env=test&table=customers", wait_until="networkidle")
    page.wait_for_selector('.dbrow.on[data-db="testpg"]')
    page.wait_for_function(
        "document.querySelector('#sql').value === 'select * from customers'")
    page.wait_for_timeout(500)
    assert queries == []
    assert page.locator("#grid .empty").count() == 1
    assert "customers" in page.title()


def test_query_deeplink_invalid_env_shows_notice_and_skips_autorun(page_envset):
    page = page_envset
    queries = []
    page.on("request", lambda r: "/api/query" in r.url and queries.append(r.url))
    qs = urlencode({"db": "shop", "env": "ghost", "sql": "select 1 as bad_env"})
    base = page.url.split("/quarry/")[0]
    page.goto(f"{base}/quarry/?{qs}", wait_until="networkidle")
    page.wait_for_selector("#toast", state="visible")
    assert "link" in page.locator("#toast").inner_text().lower()
    page.wait_for_timeout(600)
    assert queries == []





# ---------------------------------------------------------------------------
# live event channel (/api/events) — these tests need the REAL SSE stream, so
# they build their own context WITHOUT conftest.stub_events and use explicit
# selector waits (an open SSE request makes "networkidle" unreachable).
# ---------------------------------------------------------------------------

def _mk_live_page(browser, url):
    ctx = english_browser_context(browser, viewport={"width": 1280, "height": 900})
    stub_cdn(ctx)
    pg = ctx.new_page()
    pg.goto(url, wait_until="load")
    return ctx, pg


def test_workspace_file_change_refreshes_sidebar_live(_pw_browser, tmp_path):
    """Editing connections.toml on disk (CLI, agent, git pull…) must show up in
    the sidebar without a manual reload: watcher -> workspace_changed -> refetch."""
    with _running_gui(tmp_path) as base:
        ctx, page = _mk_live_page(_pw_browser, base)
        try:
            page.wait_for_selector('.dbrow[data-db="testpg"]')
            with (tmp_path / "connections.toml").open("a", encoding="utf-8") as f:
                f.write('\n[latecomer]\nurl = "postgresql://u:p@127.0.0.1:5499/x"\n'
                        'engine = "postgres"\nenv = "dev"\n')
            page.wait_for_selector('.dbrow[data-db="latecomer"]', timeout=15000)
        finally:
            ctx.close()


def test_server_upgrade_prompts_reload_banner(_pw_browser, tmp_path, monkeypatch):
    """A real backend restart closes SSE; its reconnect checks the new version.

    Only the version response is controlled, so one compiled Rust binary and
    the historical Python executable exercise the same upgrade contract.
    """
    state = {"version": "98.0.0"}
    versions = []
    with _restartable_gui_process(tmp_path) as server:
        ctx = english_browser_context(_pw_browser, viewport={"width": 1280, "height": 900})
        stub_cdn(ctx)
        ctx.add_init_script("""(() => {
            const NativeEventSource = window.EventSource;
            window.__eventDisconnects = 0;
            window.EventSource = class extends NativeEventSource {
                constructor(...args) { super(...args); this.addEventListener('error', () => window.__eventDisconnects++); }
            };
        })();""")
        def version(route):
            versions.append(state["version"])
            route.fulfill(json={"name": "Quarry", "version": state["version"]})
        ctx.route("**/api/version", version)
        page = ctx.new_page()
        try:
            page.goto(server.base, wait_until="load")
            page.wait_for_selector('.dbrow[data-db="testpg"]')
            for _ in range(20):
                if versions:
                    break
                page.wait_for_timeout(50)
            assert versions and versions[0] == "98.0.0"
            server.stop()
            page.wait_for_function("window.__eventDisconnects > 0", timeout=5000)
            state["version"] = "99.0.0"
            server.start()
            page.wait_for_selector("#upgradeBanner", timeout=20000)
            assert "99.0.0" in page.locator("#upgradeBanner").inner_text()
            assert "99.0.0" in versions
        finally:
            ctx.close()



# ---------------------------------------------------------------------------
# update-check badge (GET /api/update) — driven by a mocked API response, so
# these never depend on GitHub reachability or the background checker's
# throttle (both unit-tested against mocks in test_gui_backend.py).
# ---------------------------------------------------------------------------

def _mk_update_page(browser, url, update_body):
    ctx = english_browser_context(browser, viewport={"width": 1280, "height": 900})
    stub_cdn(ctx)
    stub_events(ctx)
    ctx.route("**/api/update", lambda route: route.fulfill(
        status=200, content_type="application/json", body=json.dumps(update_body)))
    pg = ctx.new_page()
    pg.goto(url, wait_until="networkidle")
    return ctx, pg


def test_update_badge_hidden_when_no_new_version(_pw_browser, gui_url):
    ctx, page = _mk_update_page(
        _pw_browser, gui_url, {"current": "0.5.1", "latest": "0.5.1", "available": False})
    try:
        page.wait_for_selector('.dbrow[data-db="testpg"]')
        assert page.locator("#updateBadge").count() == 0
    finally:
        ctx.close()


def test_update_badge_visible_and_dot_uses_accent_token_in_both_themes(_pw_browser, gui_url):
    """A new release makes the header badge appear; its dot resolves to
    the --accent design token in both themes (dark default, then light)."""
    ctx, page = _mk_update_page(
        _pw_browser, gui_url, {"current": "0.5.1", "latest": "9.9.9", "available": True})
    try:
        page.wait_for_selector("#updateBadge")

        def dot_color() -> str:
            return page.evaluate(
                "() => getComputedStyle("
                "document.querySelector('#updateBadge .update-dot')).backgroundColor")

        assert dot_color() == "rgb(192, 130, 79)"  # dark theme --accent (#c0824f)
        page.locator(".vg-switcher-mode").click()
        assert dot_color() == "rgb(176, 106, 52)"  # light theme --accent (#b06a34)
    finally:
        ctx.close()


@pytest.mark.parametrize("managed", [True, False], ids=["native-managed", "unmanaged"])
def test_update_panel_shows_upgrade_path_for_install(_pw_browser, gui_url, managed):
    ctx, page = _mk_update_page(
        _pw_browser, gui_url,
        {"current": "0.5.1", "latest": "9.9.9", "available": True, "managed": managed})
    try:
        page.wait_for_selector("#updateBadge")
        page.locator("#updateBadge").click()
        page.wait_for_selector("#updbox")
        text = page.locator("#updbox").inner_text()
        assert "0.5.1" in text and "9.9.9" in text
        command = page.locator("#updCmd")
        if managed:
            assert command.inner_text() == "qy update"
        else:
            assert command.count() == 0
        guide = page.locator("#upgradeGuide")
        assert guide.inner_text() == "Native installation and upgrade guide"
        assert guide.get_attribute("href").endswith("/docs/install.md")
        assert guide.get_attribute("target") == "_blank"
        release_link = page.locator("#updbox a[href*='/releases/tag/']")
        assert release_link.get_attribute("href") == (
            "https://github.com/yiminspace/quarry/releases/tag/v9.9.9")
        assert release_link.get_attribute("target") == "_blank"
    finally:
        ctx.close()


# ---------------------------------------------------------------------------
# What's New panel (GET /api/changelog) — auto-shown once when the running
# __version__ (mocked via /api/version, so this never depends on the checked-
# out repo's actual CHANGELOG.md) differs from localStorage's
# qy_last_seen_version. See useEvents.ts's checkWhatsNew.
# ---------------------------------------------------------------------------

_WHATS_NEW_VERSION = {"name": "Quarry", "version": "9.9.9"}
# Three versions on purpose: current (9.9.9), an intermediate one (9.8.0) that
# sits strictly between a hypothetical lastSeen and current, and an older one
# (9.7.0) that must never be shown regardless of lastSeen — this is what lets
# the range-filter tests below actually exercise checkWhatsNew's interval
# logic instead of trivially passing with a single-version response.
_WHATS_NEW_CHANGELOG = [
    {"version": "9.9.9", "date": "2026-07-16", "entries": ["Added a shiny new feature"]},
    {"version": "9.8.0", "date": "2026-06-01", "entries": ["Older entry not shown"]},
    {"version": "9.7.0", "date": "2026-05-01", "entries": ["Even older entry not shown"]},
]


def _mk_whats_new_context(browser):
    ctx = english_browser_context(browser, viewport={"width": 1280, "height": 900})
    stub_cdn(ctx)
    stub_events(ctx)
    ctx.route("**/api/version", lambda route: route.fulfill(
        status=200, content_type="application/json", body=json.dumps(_WHATS_NEW_VERSION)))
    ctx.route("**/api/changelog", lambda route: route.fulfill(
        status=200, content_type="application/json", body=json.dumps(_WHATS_NEW_CHANGELOG)))
    ctx.route("**/api/update", lambda route: route.fulfill(
        status=200, content_type="application/json",
        body=json.dumps({"current": "9.9.9", "latest": None, "available": False})))
    return ctx


def test_whats_new_hidden_on_first_ever_load(_pw_browser, gui_url):
    """No qy_last_seen_version recorded yet -> just set the baseline silently,
    no popup (a fresh install has nothing to compare itself against)."""
    ctx = _mk_whats_new_context(_pw_browser)
    try:
        page = ctx.new_page()
        page.goto(gui_url, wait_until="networkidle")
        page.wait_for_selector('.dbrow[data-db="testpg"]')
        assert page.locator("#whatsNewBox").count() == 0
        assert page.evaluate("localStorage.getItem('qy_last_seen_version')") == "9.9.9"
    finally:
        ctx.close()


def test_whats_new_shows_entries_after_upgrade_then_stays_hidden_on_reload(_pw_browser, gui_url):
    ctx = _mk_whats_new_context(_pw_browser)
    try:
        page = ctx.new_page()
        page.goto(gui_url, wait_until="networkidle")
        page.evaluate("localStorage.setItem('qy_last_seen_version', '0.1.0')")
        page.reload(wait_until="networkidle")

        page.wait_for_selector("#whatsNewBox")
        text = page.locator("#whatsNewBox").inner_text()
        assert "9.9.9" in text and "Added a shiny new feature" in text
        assert page.evaluate("localStorage.getItem('qy_last_seen_version')") == "9.9.9"

        page.reload(wait_until="networkidle")
        page.wait_for_selector('.dbrow[data-db="testpg"]')
        assert page.locator("#whatsNewBox").count() == 0
    finally:
        ctx.close()


def test_whats_new_only_shows_entries_strictly_after_last_seen_version(_pw_browser, gui_url):
    """/api/changelog returns 3 versions (9.9.9 current, 9.8.0, 9.7.0). With
    lastSeen=9.8.0, only the 9.9.9 entry is strictly newer than lastSeen and
    not newer than current, so it's the only one that should render — 9.8.0
    itself (== lastSeen) and 9.7.0 (older) must be excluded."""
    ctx = _mk_whats_new_context(_pw_browser)
    try:
        page = ctx.new_page()
        page.goto(gui_url, wait_until="networkidle")
        page.evaluate("localStorage.setItem('qy_last_seen_version', '9.8.0')")
        page.reload(wait_until="networkidle")

        page.wait_for_selector("#whatsNewBox")
        text = page.locator("#whatsNewBox").inner_text()
        assert "Added a shiny new feature" in text
        assert "Older entry not shown" not in text
        assert "Even older entry not shown" not in text
        assert page.evaluate("localStorage.getItem('qy_last_seen_version')") == "9.9.9"
    finally:
        ctx.close()


def test_whats_new_background_uses_bg1_token_in_both_themes(_pw_browser, gui_url):
    ctx = _mk_whats_new_context(_pw_browser)
    try:
        page = ctx.new_page()
        page.goto(gui_url, wait_until="networkidle")
        page.evaluate("localStorage.setItem('qy_last_seen_version', '0.1.0')")
        page.reload(wait_until="networkidle")
        page.wait_for_selector("#whatsNewBox")

        def box_bg() -> str:
            return page.evaluate(
                "() => getComputedStyle(document.querySelector('#whatsNewBox')).backgroundColor")

        assert box_bg() == "rgb(28, 32, 40)"  # dark theme --bg1 (#1c2028)
        # The panel is a full-viewport modal overlay, so a real mouse click at
        # the header's mode-toggle coordinates would hit-test to the overlay
        # instead (and close it, via its click-outside-closes handler). Call
        # the DOM element's own .click() to toggle the theme without going
        # through native mouse hit-testing.
        page.evaluate("document.querySelector('.vg-switcher-mode').click()")
        assert box_bg() == "rgb(255, 255, 255)"  # light theme --bg1 (#ffffff)
    finally:
        ctx.close()


# Connection-scoped navigation, overflow and shared-state regression contracts.
def test_connection_tabs_restore_mru_table_and_env(page_envset):
    page = page_envset
    _select_testpg(page)
    page.locator('.tname[data-t="customers"]').click()
    page.wait_for_selector('#grid table')
    page.locator('.tname[data-t="orders"]').click()
    page.wait_for_selector('.tname.on[data-t="orders"]')
    page.locator('.tab[data-i="0"]').click()
    page.wait_for_selector('.tname.on[data-t="customers"]')
    page.fill('.tsearch', 'orders')
    page.locator('.tsearch').press('Escape')
    page.locator('.dbrow[data-db="shop"]').click()
    assert page.locator('#tabs .tab').count() == 1
    assert page.locator('#sql').input_value() == ''
    assert page.locator('.tname.on').count() == 0
    _set_sql(page, 'select 91 as dev_draft')
    page.locator('#esw .ep[data-env="prod"]').click()
    assert page.locator('#sql').input_value() == 'select 91 as dev_draft'
    _set_sql(page, 'select 92 as prod_draft')
    page.locator('.dbrow[data-db="testpg"]').click()
    assert page.locator('#tabs .tab').count() == 2
    page.wait_for_selector('.tname.on[data-t="customers"]')
    assert page.locator('.tsearch').input_value() == ''
    assert page.locator('#sql').input_value() == 'select * from customers'
    with page.expect_download() as dl:
        page.locator('#csvBtn').click()
    assert 'name' in open(dl.value.path(), encoding='utf-8').read()
    page.reload(wait_until='networkidle')
    page.wait_for_selector('.tname.on[data-t="customers"]')
    page.locator('.dbrow[data-db="shop"]').click()
    assert page.locator('#esw .ep.on').get_attribute('data-env') == 'prod'
    assert page.locator('#sql').input_value() == 'select 92 as prod_draft'
    page.locator('#esw .ep[data-env="dev"]').click()
    assert page.locator('#sql').input_value() == 'select 91 as dev_draft'


def test_tab_preview_selection_restores_and_preserves_edited_sql(page):
    _select_testpg(page)
    page.locator('.tname[data-t="customers"]').click()
    page.locator('.tname[data-t="orders"]').click()
    page.locator('#side [data-grp]').first.click()
    assert page.locator('#side .gbody').first.is_hidden()
    page.locator('.tab[data-i="0"]').click()
    page.wait_for_selector('.tname.on[data-t="customers"]')
    assert page.locator('#side .gbody').first.is_visible()
    _set_sql(page, 'select c.id from customers c join orders o on c.id = o.customer_id')
    assert page.locator('.tname.on').count() == 0
    page.locator('.tname[data-t="customers"]').click()
    assert page.locator('#tabs .tab').count() == 3
    page.locator('.tab[data-i="0"]').click()
    assert 'join orders' in page.locator('#sql').input_value()
    assert page.locator('.tname.on').count() == 0
    page.locator('.tname[data-t="customers"]').click()
    assert page.locator('#tabs .tab').count() == 3  # reuse, never duplicate the preview
    page.wait_for_selector('.tname.on[data-t="customers"]')


def test_tab_close_uses_mru_and_keeps_last_close_in_same_group(page_envset):
    page = page_envset
    _select_testpg(page)
    _set_sql(page, 'select 11 as other_database')
    page.locator('.dbrow[data-db="shop"]').click()
    for value in ['first', 'second', 'third']:
        if value != 'first':
            page.locator('#tabAdd').click()
        _set_sql(page, f'select 1 as {value}')
    page.locator('.tab[data-i="0"]').click()
    page.locator('.tab[data-i="2"]').click()
    page.locator('.tab.on .x').click()
    assert page.locator('#sql').input_value() == 'select 1 as first'
    page.locator('#tabList').click()
    page.locator('#closeOtherTabs').click()
    page.locator('.tab.on .x').click()
    assert page.locator('#qtitle').inner_text() == 'shop'
    assert page.locator('#queryEmptyState').is_visible()
    assert page.locator('#sql').count() == 0
    assert page.locator('#tabs .tab').count() == 0
    page.locator('#histBtn').click()
    for value in ['first', 'second', 'third']:
        assert page.locator('.modal .hitem', has_text=f'as {value}').count() == 1
    page.keyboard.press('Escape')
    page.locator('.dbrow[data-db="testpg"]').click()
    assert page.locator('#sql').input_value() == 'select 11 as other_database'


def test_tab_overflow_search_keyboard_and_scoped_bulk_close(page_envset):
    page = page_envset
    _select_testpg(page)
    _set_sql(page, 'select 10 as keep_other_group')
    page.locator('.dbrow[data-db="shop"]').click()
    for i in range(15):
        if i:
            page.locator('#tabAdd').click()
        _set_sql(page, f'select * from long_table_name_{i:02d}')
    page.set_viewport_size({'width': 1000, 'height': 800})
    assert page.locator('#tabs .tab').count() == 15
    assert page.eval_on_selector('#tabs', 'e => e.scrollWidth > e.clientWidth')
    assert page.eval_on_selector('#tabs .tab', 'e => e.getBoundingClientRect().width <= 240')
    assert page.eval_on_selector('#tabs', '''e => {
        const strip = e.getBoundingClientRect(), tab = e.querySelector('.tab').getBoundingClientRect();
        return tab.height === 30 && tab.top >= strip.top && tab.bottom <= strip.bottom && e.parentElement.getBoundingClientRect().height === 42;
    }''')
    assert page.eval_on_selector('#tabAdd', 'e => { const r=e.getBoundingClientRect(); return r.left >= 0 && r.right <= innerWidth; }')
    page.eval_on_selector('#tabs', 'e => { e.scrollLeft = e.scrollWidth; e.dispatchEvent(new Event("scroll")); }')
    page.wait_for_function('document.querySelector("#tabScrollRight").disabled')
    assert page.locator('#tabScrollLeft').is_enabled()
    before_scroll = page.eval_on_selector('#tabs', 'e => e.scrollLeft')
    page.locator('#tabScrollLeft').click()
    page.wait_for_function('(before) => document.querySelector("#tabs").scrollLeft < before', arg=before_scroll)
    page.wait_for_function('!document.querySelector("#tabScrollRight").disabled')
    page.locator('#tabScrollRight').click()
    page.wait_for_function('(before) => document.querySelector("#tabs").scrollLeft >= before - 1', arg=before_scroll)
    page.locator('#tabList').click()
    page.fill('.tab-menu input', 'name_03')
    assert page.locator('.tab-menu-items button').count() == 1
    page.locator('.tab-menu-items button').click()
    assert page.locator('#sql').input_value().endswith('name_03')
    assert page.eval_on_selector('#tabs', '''e => {
        const r=e.getBoundingClientRect(), a=e.querySelector('.on').getBoundingClientRect();
        return a.left >= r.left - 1 && a.right <= r.right + 1;
    }''')
    page.locator('.tab.on').focus()
    page.keyboard.press('ArrowRight')
    assert page.locator('#sql').input_value().endswith('name_04')
    page.keyboard.press('Home')
    assert page.locator('#sql').input_value().endswith('name_00')
    page.keyboard.press('End')
    assert page.locator('#sql').input_value().endswith('name_14')
    page.locator('#tabList').click()
    page.fill('.tab-menu input', 'no such tab')
    assert page.locator('.tab-menu-empty').is_visible()
    page.keyboard.press('Escape')
    assert page.locator('.tab-menu').get_attribute('open') is None
    page.locator('#tabList').click()
    page.locator('#sql').click()
    assert page.locator('.tab-menu').get_attribute('open') is None
    page.locator('#tabList').click()
    page.fill('.tab-menu input', 'name_03')
    page.locator('.tab-menu-items button').click()
    page.locator('#tabList').click()
    page.locator('#closeRightTabs').click()
    assert page.locator('#tabs .tab').count() == 4
    page.locator('#tabList').click()
    page.locator('#closeOtherTabs').click()
    assert page.locator('#tabs .tab').count() == 1
    page.locator('.dbrow[data-db="testpg"]').click()
    assert page.locator('#sql').input_value() == 'select 10 as keep_other_group'


def test_close_all_preserves_more_than_100_tab_drafts(page):
    tabs = [
        {
            'id': f't{i}', 'title': f'draft {i}', 'sql': f'select {i} as draft_{i}',
            'db': 'testpg', 'env': 'test', 'visited': i,
        }
        for i in range(105)
    ]
    page.evaluate(
        "([tabs]) => { localStorage.setItem('qy_tabs', JSON.stringify(tabs)); localStorage.setItem('qy_ati', '104'); }",
        [tabs],
    )
    page.reload(wait_until='networkidle')
    page.wait_for_function("document.querySelectorAll('#tabs .tab').length === 105")
    assert page.locator('#tabs .tab').count() == 105

    page.locator('#tabList').click()
    page.locator('#closeAllTabs').click()
    assert page.locator('#queryEmptyState').is_visible()
    history = page.evaluate("JSON.parse(localStorage.getItem('qy_hist') || '[]')")
    sql = {entry['sql'] for entry in history}
    assert 'select 0 as draft_0' in sql
    assert 'select 104 as draft_104' in sql


def test_tabs_do_not_move_between_workspaces_with_same_db(page_envset):
    page = page_envset
    page.locator('.dbrow[data-db="shop"]').click()
    _set_sql(page, 'select 88 as old_workspace_draft')
    response = page.request.get(page.url.split('/quarry/')[0] + '/api/connections').json()
    for group in response['groups']:
        group['ws'] = '/different/workspace'
        for item in group['items']:
            for env in item['envs']:
                env['workspace'] = group['ws']
                if 'targetId' in env:
                    # Distinct from the original target. Fixture IDs stay in
                    # the browser while metadata uses the seeded test server.
                    env['targetId'] = f"fixture-replacement:{env['targetId']}"
    page.route('**/api/connections', lambda route: route.fulfill(json=response))
    page.goto(page.url.split('?')[0], wait_until='networkidle')
    assert page.locator('#sql').input_value() == 'select 88 as old_workspace_draft'
    assert page.locator('#qtitle').inner_text() == 'No connection selected'
    page.locator('.dbrow[data-db="shop"]').click()
    assert page.locator('#sql').input_value() == ''
    saved = page.evaluate("JSON.parse(localStorage.getItem('qy_tabs'))")
    assert saved[0]['sql'] == 'select 88 as old_workspace_draft'
    assert saved[-1]['workspace'] == '/different/workspace'


@pytest.mark.parametrize('close_method', ['button', 'middle', 'keyboard', 'all'])
def test_close_last_tab_shows_empty_and_survives_reload(page, close_method):
    _select_testpg(page)
    _run_sql(page, 'select 42 as final_tab_result')
    if close_method == 'button':
        page.locator('.tab.on .x').click()
    elif close_method == 'middle':
        page.locator('.tab.on').click(button='middle')
    elif close_method == 'keyboard':
        page.keyboard.press('Control+Shift+W')
    else:
        page.locator('#tabList').click()
        page.locator('#closeAllTabs').click()
    page.wait_for_selector('#queryEmptyState')
    assert page.locator('#tabs .tab').count() == 0
    assert page.locator('#sql, #grid, #status').count() == 0
    assert page.locator('.tname.on').count() == 0
    assert page.locator('#qtitle').inner_text() == 'testpg'
    assert page.evaluate("JSON.parse(localStorage.getItem('qy_tabs'))") == []
    assert page.evaluate("JSON.parse(localStorage.getItem('qy_tabres'))") == []
    queries = []
    page.on('request', lambda r: '/api/query' in r.url and queries.append(r.url))
    page.reload(wait_until='networkidle')
    page.wait_for_selector('#queryEmptyState')
    assert queries == []
    assert page.locator('#tabs .tab').count() == 0
    assert page.locator('#qtitle').inner_text() == 'testpg'
    page.locator('#histBtn').click()
    page.locator('.modal .hitem', has_text='final_tab_result').click()
    page.wait_for_selector('#sql')
    assert page.locator('#sql').input_value() == 'select 42 as final_tab_result'
    assert queries == []  # recalling a draft does not run it
    page.locator('.tab.on .x').click()
    page.locator('#emptyNewTab').click()
    assert page.locator('#tabs .tab').count() == 1
    assert page.locator('#sql').input_value() == ''


def test_close_all_tabs_is_scoped_and_empty_group_stays_empty(page_envset):
    page = page_envset
    _select_testpg(page)
    _set_sql(page, 'select 7 as other_connection')
    page.locator('.dbrow[data-db="shop"]').click()
    _set_sql(page, 'select 8 as dev_draft')
    page.locator('#tabAdd').click()
    _set_sql(page, 'select 9 as dev_draft_two')
    page.locator('#esw .ep[data-env="prod"]').click()
    _set_sql(page, 'select 10 as prod_draft')
    page.locator('#esw .ep[data-env="dev"]').click()
    page.locator('#tabList').click()
    page.locator('#closeAllTabs').click()
    page.wait_for_selector('#queryEmptyState')
    page.locator('#esw .ep[data-env="prod"]').click()
    assert page.locator('#sql').input_value() == 'select 10 as prod_draft'
    page.locator('#esw .ep[data-env="dev"]').click()
    page.wait_for_selector('#queryEmptyState')
    page.reload(wait_until='networkidle')
    page.wait_for_selector('#queryEmptyState')
    assert page.locator('#esw .ep.on').get_attribute('data-env') == 'dev'
    page.locator('.dbrow[data-db="testpg"]').click()
    assert page.locator('#sql').input_value() == 'select 7 as other_connection'
    page.locator('.dbrow[data-db="shop"]').click()
    # The last tab used on this db was prod, since dev is empty; explicitly revisit dev.
    page.locator('#esw .ep[data-env="dev"]').click()
    page.wait_for_selector('#queryEmptyState')
    page.locator('.tname[data-t="customers"]').click()
    page.wait_for_selector('#sql')
    page.wait_for_selector('.tname.on[data-t="customers"]')
    assert page.locator('#tabs .tab').count() == 1
    assert page.locator('#sql').input_value() == 'select * from customers'
    page.locator('#tabList').click()
    page.locator('#closeAllTabs').click()
    page.locator('#tabAdd').click()
    assert page.locator('#sql').input_value() == ''
    assert page.locator('#esw .ep.on').get_attribute('data-env') == 'dev'


def test_closed_query_response_cannot_resurrect_tab(page):
    _select_testpg(page)
    _set_sql(page, "select pg_sleep(0.7), 17 as late_result")
    page.locator('#runBtn').click()
    page.wait_for_selector('#grid .spin')
    page.locator('.tab.on .x').click()
    page.wait_for_selector('#queryEmptyState')
    page.wait_for_timeout(1000)
    assert page.locator('#tabs .tab').count() == 0
    assert page.evaluate("JSON.parse(localStorage.getItem('qy_tabs'))") == []
    page.locator('#emptyNewTab').click()
    assert page.locator('#grid table').count() == 0


def test_saved_query_opens_from_empty_group(page_noparam):
    page = page_noparam
    _select_testpg(page)
    page.locator('.tab.on .x').click()
    page.wait_for_selector('#queryEmptyState')
    page.locator('.qname[data-q="all-cust"]').click()
    page.wait_for_selector('#grid table tbody tr')
    assert page.locator('#tabs .tab').count() == 1
    assert page.locator('#qtitle').inner_text() == 'testpg'


def test_alt_table_opens_editor_from_empty_without_running(page):
    _select_testpg(page)
    page.locator('.tab.on .x').click()
    page.wait_for_selector('#queryEmptyState')
    requests = []
    page.on('request', lambda r: '/api/query' in r.url and requests.append(r.url))
    page.locator('.tname[data-t="customers"]').click(modifiers=['Alt'])
    page.wait_for_selector('#sql')
    assert page.locator('#sql').input_value() == 'select * from customers'
    assert requests == []
    assert page.locator('#grid table').count() == 0


def test_redis_key_opens_editor_from_empty_group(page_redis):
    page = page_redis
    page.locator('.dbrow[data-db="testredis"]').click()
    page.wait_for_selector('.tname[data-key="qygui:sess:1"]')
    page.locator('.tab.on .x').click()
    page.wait_for_selector('#queryEmptyState')
    page.locator('.tname[data-key="qygui:sess:1"]').click()
    page.wait_for_selector('#grid table tbody tr')
    assert page.locator('#tabs .tab').count() == 1
    assert page.locator('#sql').input_value() == '# qygui:sess:1'


@pytest.fixture()
def page_explicit_production(_pw_browser, tmp_path):
    config = ENVSET_TOML.replace('production = true', 'production = false') + f'''
[shop_jp]
url = "{TEST_DB_URL}"
engine = "postgres"
env = "jp"
production = true
db = "shop"
group = "acme"
'''
    with _running_gui(tmp_path, extra_conn=config) as url:
        ctx, page = _mk_page(_pw_browser, url)
        try:
            yield page
        finally:
            ctx.close()


def test_production_context_follows_connection_without_toasts(page_explicit_production):
    page = page_explicit_production
    page.locator('.dbrow[data-db="shop"]').click()
    _set_sql(page, 'select 42 as production_manual')
    queries = []
    page.on('request', lambda r: '/api/query' in r.url and queries.append(r.post_data_json))

    def assert_context(production):
        assert page.locator('.app-shell').get_attribute('data-production') == str(production).lower()
        assert page.locator('header #prodBadge, .qhead #prodBadge, .qhead .production-status').count() == 0
        assert page.locator('#productionHint').count() == 0
        assert page.locator('#runBtn').get_attribute('aria-describedby') is None
        assert page.locator('#toast').is_hidden()
        if production:
            assert page.locator('.tab-navigation .tab-context #prodBadge').inner_text().strip() == 'Production'
            assert page.locator('#prodBadge').get_attribute('title') == 'Production connection — Auto-run is off by default'
            assert page.locator('#sql').get_attribute('aria-describedby') == 'prodBadge'
        else:
            assert page.locator('#prodBadge').count() == 0
            assert page.locator('#sql').get_attribute('aria-describedby') is None
        assert page.locator('.tab-navigation .tab-context').count() == 1
        assert page.locator('.edwrap #prodBadge, .production-watermark').count() == 0

    assert_context(False)
    # Environment names are labels: jp is protected, while prod is not.
    page.locator('#esw .ep[data-env="jp"]').click()
    page.locator('#prodBadge').wait_for()
    assert_context(True)
    assert page.locator('#sql').input_value() == 'select 42 as production_manual'
    page.wait_for_timeout(250)
    assert queries == []
    page.locator('#runBtn').click()
    page.wait_for_selector('#grid table tbody tr')
    assert len(queries) == 1 and queries[0]['env'] == 'jp'
    assert_context(True)  # the context remains after an explicit run

    page.locator('#esw .ep[data-env="prod"]').click()
    page.wait_for_selector('#grid table tbody tr')
    assert len(queries) == 2 and queries[-1]['env'] == 'prod'
    assert_context(False)
    page.locator('#esw .ep[data-env="jp"]').click()
    assert_context(True)
    page.reload(wait_until='networkidle')
    page.locator('#prodBadge').wait_for()
    assert_context(True)
    assert len(queries) == 2

    # Closing the final editor does not disguise the connection's production state.
    page.locator('.tab.on .x').click()
    page.wait_for_selector('#queryEmptyState')
    assert page.locator('.app-shell').get_attribute('data-production') == 'true'
    assert page.locator('.tab-navigation .tab-context #prodBadge').is_visible()
    assert page.locator('header #prodBadge, .qhead #prodBadge').count() == 0
    assert page.locator('#productionHint').count() == 0
    page.reload(wait_until='networkidle')
    page.wait_for_selector('#queryEmptyState')
    assert page.locator('.app-shell').get_attribute('data-production') == 'true'
    assert page.locator('.tab-navigation .tab-context #prodBadge').is_visible()
    assert page.locator('header #prodBadge, .qhead #prodBadge').count() == 0
    assert page.locator('#productionHint').count() == 0
    assert page.locator('#toast').is_hidden()
    assert len(queries) == 2
    page.locator('#emptyNewTab').click()
    assert_context(True)
    _select_testpg(page)
    assert_context(False)


@pytest.mark.parametrize('width', [1280, 900])
@pytest.mark.parametrize('lang', ['en', 'zh'])
def test_production_context_has_stable_layout(page_envset, width, lang):
    page = page_envset
    page.set_viewport_size({'width': width, 'height': 900})
    if lang == 'zh':
        page.locator('.vg-lang-switch').click()
    page.locator('.dbrow[data-db="shop"]').click()
    page.locator('#esw .ep').first.wait_for()

    def geometry():
        return page.evaluate('''() => Object.fromEntries([
            '.qhead', '.connection-context', '#qtitle', '#esw', '#ciBtn',
            '#esw [data-env="dev"]', '#esw [data-env="prod"]',
            '#tabs', '.tab-context', '.edwrap', '#runBtn', '#runModeBtn', '#maxRows'
        ].map(selector => {
            const {x, y, width, height} = document.querySelector(selector).getBoundingClientRect();
            return [selector, {x, y, width, height}];
        }))''')

    baseline = geometry()
    for env in ('prod', 'dev', 'prod', 'dev'):
        page.locator(f'#esw .ep[data-env="{env}"]').click()
        page.wait_for_function('(production) => document.querySelector(".app-shell").dataset.production === production',
                               arg=str(env == 'prod').lower())
        current = geometry()
        for selector, dimensions in baseline.items():
            for dimension, value in dimensions.items():
                assert current[selector][dimension] == pytest.approx(value, abs=0.5), (width, lang, env, selector, dimension)
        if env == 'prod':
            label = page.locator('#prodBadge').bounding_box()
            editor = page.locator('.edwrap').bounding_box()
            context = page.locator('.tab-context').bounding_box()
            assert label['x'] >= context['x']
            assert label['x'] + label['width'] <= context['x'] + context['width']
            assert label['y'] >= context['y']
            assert label['y'] + label['height'] <= context['y'] + context['height']
            assert label['y'] + label['height'] <= editor['y']
            assert page.locator('#prodBadge').inner_text().strip() == ('生产环境' if lang == 'zh' else 'Production')
            assert page.locator('header #prodBadge, .qhead #prodBadge').count() == 0
    assert page.locator('#prodBadge, .production-status, .production-watermark').count() == 0
    assert page.locator('.tab-navigation .tab-context').count() == 1


def test_production_tab_context_leaves_sql_unobstructed_when_scrolled_or_resized(page_envset):
    page = page_envset
    page.locator('.dbrow[data-db="shop"]').click()
    page.locator('#esw .ep[data-env="prod"]').click()
    badge = page.locator('.tab-navigation .tab-context #prodBadge')
    badge.wait_for()
    assert page.locator('.edwrap #prodBadge, .production-watermark').count() == 0
    assert page.locator('#sql').get_attribute('aria-describedby') == 'prodBadge'
    requests = _capture_query_requests(page)

    # Connection context stays outside the editable SQL surface.
    box = page.locator('.edwrap').bounding_box()
    badge_before = badge.bounding_box()
    assert badge_before['y'] + badge_before['height'] <= box['y']
    x, y = box['x'] + box['width'] - 24, box['y'] + box['height'] - 24
    assert page.evaluate('([x, y]) => document.elementFromPoint(x, y)?.id', [x, y]) == 'sql'
    page.mouse.click(x, y)
    assert page.locator('#sql').evaluate('el => el === document.activeElement')
    sql = 'select 42 as context_probe'
    page.keyboard.insert_text(sql)
    assert page.locator('#sql').input_value() == sql
    page.keyboard.press('ControlOrMeta+Enter')
    page.wait_for_selector('#grid td[data-v="42"]')
    assert len(requests) == 1 and requests[0]['body']['sql'] == sql
    assert badge.is_visible()

    long_sql = '\n'.join(f'-- scroll line {index}' for index in range(60)) + '\n' + sql
    _set_sql(page, long_sql)
    page.locator('#sql').evaluate('el => { el.scrollTop = 0; el.dispatchEvent(new Event("scroll")); }')
    before_scroll = badge.bounding_box()
    page.locator('#sql').hover(position={'x': 20, 'y': 20})
    page.mouse.wheel(0, 600)
    page.wait_for_function('document.querySelector("#sql").scrollTop > 0')
    after_scroll = badge.bounding_box()
    for dimension in ('x', 'y', 'width', 'height'):
        assert after_scroll[dimension] == pytest.approx(before_scroll[dimension], abs=0.5)

    editor_before = page.locator('.edwrap').bounding_box()
    _drag(page, '#edresizer', 0, 70)
    editor_after = page.locator('.edwrap').bounding_box()
    assert editor_after['height'] >= editor_before['height'] + 50
    for dimension in ('x', 'y', 'width', 'height'):
        assert badge.bounding_box()[dimension] == pytest.approx(before_scroll[dimension], abs=0.5)
    assert page.locator('#sql').input_value() == long_sql
    assert len(requests) == 1  # Scrolling and resizing never execute the edited SQL.
    page.locator('#esw .ep[data-env="dev"]').click()
    assert page.locator('#prodBadge').count() == 0
    assert page.locator('#sql').get_attribute('aria-describedby') is None


def test_single_production_connection_context_is_localized(page):
    def production_connections(route):
        response = route.fetch()
        data = response.json()
        for group in data['groups']:
            for item in group['items']:
                for env in item['envs']:
                    env['production'] = True
        route.fulfill(response=response, json=data)

    page.route('**/api/connections', production_connections)
    page.reload(wait_until='networkidle')
    _select_testpg(page)
    assert page.locator('#esw .ep').count() == 0
    assert page.locator('.tab-navigation .tab-context #prodBadge').inner_text().strip() == 'Production'
    assert page.locator('header #prodBadge, .qhead #prodBadge').count() == 0
    assert page.locator('#productionHint').count() == 0
    page.locator('.vg-lang-switch').click()
    page.wait_for_function("document.querySelector('#prodBadge')?.textContent.trim() === '生产环境'")
    assert page.locator('#prodBadge').get_attribute('title') == '生产连接：自动运行默认关闭'
    assert page.locator('#runBtn').get_attribute('aria-describedby') is None
    assert page.locator('#sql').get_attribute('aria-describedby') == 'prodBadge'
    assert page.locator('.app-shell').get_attribute('data-production') == 'true'
    assert page.locator('#toast').is_hidden()

    def removed_connection(route):
        response = route.fetch()
        data = response.json()
        data['groups'] = []
        route.fulfill(response=response, json=data)

    page.route('**/api/connections', removed_connection)
    page.reload(wait_until='networkidle')
    assert page.locator('.app-shell').get_attribute('data-production') == 'false'
    assert page.locator('#prodBadge, #productionHint').count() == 0
    assert page.locator('#runBtn').get_attribute('aria-describedby') is None
    assert page.locator('#sql').get_attribute('aria-describedby') is None


def test_env_preview_autorun_uses_explicit_production(page_explicit_production):
    page = page_explicit_production
    page.locator('.dbrow[data-db="shop"]').click()
    page.locator('#tbl-panel .tname[data-t="customers"]').click(modifiers=['Alt'])
    queries = []
    page.on('request', lambda r: '/api/query' in r.url and queries.append(r.post_data_json))
    page.locator('#esw .ep[data-env="jp"]').click()
    page.locator('#prodBadge').wait_for(state='visible')
    assert page.locator('#sql').input_value() == 'select * from customers'
    page.wait_for_timeout(250)
    assert queries == []
    page.locator('#esw .ep[data-env="prod"]').click()
    page.locator('#prodBadge').wait_for(state='hidden')
    page.wait_for_selector('#grid table tbody tr')
    assert len(queries) == 1 and queries[0]['env'] == 'prod'
    page.locator('#esw .ep[data-env="jp"]').click()
    page.locator('#esw .ep[data-env="prod"]').click()
    page.wait_for_timeout(250)
    assert len(queries) == 1  # returning restores the saved result
    page.locator('#esw .ep[data-env="dev"]').click()
    page.wait_for_selector('#grid table tbody tr')
    assert len(queries) == 2 and queries[-1]['env'] == 'dev'


def test_env_manual_sql_carries_and_autoruns_except_production(page_explicit_production):
    page = page_explicit_production
    page.locator('.dbrow[data-db="shop"]').click()
    _set_sql(page, 'SELECT 42 AS handwritten')
    queries = []
    page.on('request', lambda r: '/api/query' in r.url and queries.append(r.post_data_json))
    page.locator('#esw .ep[data-env="jp"]').click()
    assert page.locator('#sql').input_value() == 'SELECT 42 AS handwritten'
    page.wait_for_timeout(250)
    assert queries == []
    page.locator('#esw .ep[data-env="prod"]').click()
    page.wait_for_selector('#grid table tbody tr')
    assert queries[-1]['sql'] == 'SELECT 42 AS handwritten'
    assert queries[-1]['env'] == 'prod'
    _set_sql(page, 'SELECT 7 AS destination_draft')
    page.locator('#esw .ep[data-env="dev"]').click()
    page.wait_for_function("document.querySelector('#grid').textContent.includes('handwritten')")
    assert page.locator('#sql').input_value() == 'SELECT 42 AS handwritten'
    page.locator('#esw .ep[data-env="prod"]').click()
    page.wait_for_function("document.querySelector('#grid').textContent.includes('handwritten')")
    assert page.locator('#sql').input_value() == 'SELECT 7 AS destination_draft'
    page.wait_for_timeout(300)
    assert len(queries) == 2  # draft and last executed result are both preserved
    with page.expect_download() as download:
        page.locator('#csvBtn').click()
    assert 'handwritten' in open(download.value.path(), encoding='utf-8').read()
    page.locator('#runBtn').click()
    page.wait_for_function("document.querySelector('#grid').textContent.includes('destination_draft')")
    assert len(queries) == 3  # only explicit Run replaces the saved result
    page.locator('#esw .ep[data-env="dev"]').click()
    page.locator('#esw .ep[data-env="prod"]').click()
    page.wait_for_timeout(300)
    assert page.locator('#sql').input_value() == 'SELECT 7 AS destination_draft'
    assert 'destination_draft' in page.locator('#grid').inner_text()
    assert len(queries) == 3


@pytest.mark.parametrize('mode', ['dark', 'light'])
def test_workbench_visual_hierarchy(page_envset, mode):
    page = page_envset
    page.locator('.dbrow[data-db="shop"]').click()
    page.evaluate('(mode) => document.documentElement.dataset.mode = mode', mode)
    def matches(selector, prop, value, pseudo=None):
        return page.evaluate("""([selector, prop, value, pseudo]) => {
            const expected = document.createElement('span');
            expected.style[prop] = value;
            document.body.append(expected);
            const color = getComputedStyle(expected)[prop]; expected.remove();
            return getComputedStyle(document.querySelector(selector), pseudo)[prop] === color;
        }""", [selector, prop, value, pseudo])
    assert matches('#tabs .on', 'backgroundColor', 'var(--surf-2)')
    assert matches('#tabs .on', 'borderTopColor', 'color-mix(in srgb,var(--acc) 42%,var(--ui-border))')
    assert page.eval_on_selector('#tabs .on', 'e => getComputedStyle(e).fontWeight') == '600'
    assert matches('#esw .on', 'backgroundColor', 'color-mix(in srgb,var(--acc) 20%,var(--surf-1))')
    assert matches('#esw .on', 'borderTopColor', 'var(--acc)')
    assert page.eval_on_selector('#esw .on', 'e => getComputedStyle(e).fontWeight') == '600'
    assert matches('#esw .on', 'color', 'var(--fg)')
    assert matches('.run-split', 'backgroundColor', 'color-mix(in srgb,var(--acc) 10%,var(--surf-1))')
    assert matches('#runBtn', 'backgroundColor', 'var(--acc)')
    assert matches('#runBtn', 'color', 'var(--fill-ink)')


def test_many_long_environments_scroll_instead_of_pushing_navigation_out(page_envset):
    page = page_envset
    page.set_viewport_size({'width': 900, 'height': 800})
    page.locator('.dbrow[data-db="shop"]').click()
    page.locator('#esw .ep').first.wait_for()
    # Simulate a connection with many long environment labels (layout only).
    page.evaluate('''() => {
        const strip = document.querySelector('#esw'), source = strip.querySelector('.ep');
        for (let i = 0; i < 10; i++) {
            const clone = source.cloneNode(true);
            clone.textContent = 'environment-with-a-long-label-' + i;
            strip.append(clone);
        }
    }''')
    assert page.locator('#esw').evaluate('el => el.scrollWidth > el.clientWidth')
    capsule = page.locator('.vg-qhead').bounding_box()
    nav = page.locator('.tab-navigation').bounding_box()
    assert capsule['width'] <= nav['width'] * 0.44 + 1
    assert page.locator('#tabs').bounding_box()['width'] >= 100
    for selector in ('#tabAdd', '#tabList'):
        box = page.locator(selector).bounding_box()
        assert box['x'] >= nav['x'] and box['x'] + box['width'] <= nav['x'] + nav['width'] + 1, selector


@pytest.mark.parametrize("lang", ["en", "zh"])
def test_icon_hover_hints_cover_header_workbench_and_modals(page, lang):
    from playwright.sync_api import expect

    if lang == "zh":
        page.locator(".vg-lang-switch").click()
        expect(page.locator("#runLbl")).to_have_text("运行")
    assert page.locator("#roBadge").count() == 0
    header_icons = ["#wsBtn", "#kaBadge", "#healthBtn", ".vg-lang-switch",
                    ".vg-switcher-mode", ".vg-switcher-trigger"]
    for selector in header_icons:
        button = page.locator(selector)
        button.hover()
        expect(button).to_have_attribute("title", button.get_attribute("aria-label"))
        assert button.get_attribute("title").strip()

    mode = page.locator(".vg-switcher-mode")
    before = mode.get_attribute("title")
    mode.click()
    expect(mode).not_to_have_attribute("title", before)
    mode.hover()
    expect(mode).to_have_attribute("title", mode.get_attribute("aria-label"))

    _select_testpg(page)
    for selector in ["#ciBtn", "#tabAdd", "#tabList", "#runBtn", "#fmtBtn",
                     "#csvBtn", "#jsonBtn", "#histBtn", "#linkBtn", ".treload"]:
        if selector == '.treload':
            page.locator('.dbrow.on').hover()
        button = page.locator(selector)
        button.hover()
        assert (button.get_attribute("title") or "").strip(), selector
    close = page.locator("#tabs button[aria-label^='Close tab'], #tabs button[aria-label^='关闭']").first
    close.hover()
    assert close.get_attribute("title")
    group = page.locator("[data-grp]").first
    group.hover()
    previous = group.get_attribute("title")
    group.click()
    expect(group).not_to_have_attribute("title", previous)
    group.click()

    page.locator("#ciBtn").click()
    for selector in ["#ciEye", "#ciCopy"]:
        button = page.locator(selector)
        button.hover()
        assert button.get_attribute("title")
    eye = page.locator("#ciEye")
    previous = eye.get_attribute("title")
    eye.click()
    expect(eye).not_to_have_attribute("title", previous)
    page.keyboard.press("Escape")
    page.locator("#wsBtn").click()
    for button in page.locator(".wsdel").all():
        button.hover()
        assert button.get_attribute("title")


def test_saved_queries_stay_in_owning_workspace(page_noparam):
    page = page_noparam
    tree = page.request.get(page.url.split('/quarry/')[0] + '/api/connections').json()
    item = next(i for g in tree['groups'] for i in g['items'] if i['db'] == 'testpg')
    target = item['envs'][0].setdefault('targetId', 'fixture-testpg')
    tree['groups'] = [dict(ws='/ws/one', group='One', items=[item]),
                      dict(ws='/ws/two', group='Two', items=[])]
    tree['workspaces'] = ['/ws/one', '/ws/two', '/ws/only-queries']
    queries = [dict(name='same', db='testpg', ws=f'/ws/{ws}', queryId=ws,
                    desc='', sql=f'SELECT {n}', params=[])
               for n, ws in enumerate(['one', 'two', 'only-queries'], 1)]
    # The mock allows workspace two to use a validated sibling in workspace
    # one. Keep the workspace with no eligible connection listed in the sidebar.
    queries[0].update(targetIds=[target], ownerTargetIds=[target])
    queries[1].update(targetIds=[target], ownerTargetIds=[])
    queries[2].update(targetIds=[], ownerTargetIds=[])
    # Exercise the modal path as well as direct execution with identical names.
    queries[1]['params'] = [dict(name='x', type=None, required=False, default='1')]
    page.route('**/api/connections', lambda r: r.fulfill(json=tree))
    page.route('**/api/queries', lambda r: r.fulfill(json=queries))
    runs = []
    def run(route):
        body = route.request.post_data_json
        runs.append(body)
        route.fulfill(json=dict(columns=[dict(name='value', type='int4')], rows=[[1]],
                                sql='SELECT 1', db='testpg', env='test', elapsed_ms=1,
                                truncated=False))
    page.route('**/api/run', run)
    page.reload(wait_until='networkidle')
    one = page.locator('[data-saved-ws="/ws/one"]')
    two = page.locator('[data-saved-ws="/ws/two"]')
    only = page.locator('[data-saved-ws="/ws/only-queries"]')
    one.wait_for()
    assert only.is_visible()  # no connection group for this workspace
    assert page.locator('#side > div > [data-saved-ws]').count() == 0
    q1 = one.locator('xpath=..').locator('.qname')
    q2 = two.locator('xpath=..').locator('.qname')
    one.click()
    assert q1.is_hidden() and q2.is_visible()
    page.locator('[data-gkey="/ws/two::Two"]').click()
    assert two.is_hidden() and q2.is_hidden()
    page.reload(wait_until='networkidle')
    one.wait_for()
    assert q1.is_hidden() and two.is_hidden()
    page.locator('[data-gkey="/ws/two::Two"]').click()
    q2.click()
    page.locator('.modal').wait_for()
    page.locator('.modal input').first.press('Enter')
    page.wait_for_function('document.querySelector("#grid table") !== null')
    assert runs[-1]['queryId'] == 'two'
    assert runs[-1]['target'] == target
    one.click()
    with page.expect_response('**/api/run'):
        q1.click()
    assert runs[-1]['queryId'] == 'one'
    assert runs[-1]['target'] == target


def test_row_record_link_uses_result_context_and_does_not_execute(page_clip):
    page = page_clip
    _select_testpg(page)
    _run_sql(page, 'select * from customers order by id')
    source_sql = page.locator('#sql').input_value()
    first_id = page.locator('#grid tbody tr').first.locator('td').nth(1).inner_text()
    _set_sql(page, 'select 123 as later_editor_draft')
    original_tab = page.locator('#tabs [aria-selected="true"]').get_attribute('data-i')
    page.locator('#tabAdd').click()
    _run_sql(page, 'select * from customers where id = 2')
    page.locator('#tabs [data-i="' + original_tab + '"]').click()
    requests = []
    page.on('request', lambda req: requests.append(req.url) if req.method == 'POST'
            and (req.url.endswith('/api/query') or req.url.endswith('/api/run')) else None)
    page.locator('#grid tbody tr').first.locator('td').first.click()
    button = page.locator('#recordLinkBtn')
    from playwright.sync_api import expect
    expect(button).to_be_enabled()
    button.click()
    page.wait_for_function("navigator.clipboard.readText().then(s => s.includes('sql='))")
    link = page.evaluate('navigator.clipboard.readText()')
    params = parse_qs(urlparse(link).query)
    assert params['db'] == ['testpg']
    assert params['env'] == ['test']
    assert params['table'] == ['customers']
    assert params['sql'] == [f'SELECT * FROM "customers" WHERE "id" = {first_id};']
    assert urlparse(link).netloc == urlparse(page.url).netloc
    assert page.locator('#sql').input_value() == 'select 123 as later_editor_draft'
    assert not requests
    page.keyboard.press('Escape')
    # Round-trip through the existing link handler with default Auto enabled.
    page.goto(link, wait_until='networkidle')
    assert page.locator('#sql').input_value() == params['sql'][0]
    page.wait_for_selector('#grid tbody tr')
    assert page.locator('#grid tbody tr').count() == 1
    assert source_sql != params['sql'][0]


def test_row_record_link_disabled_reason_and_metadata_failure(page_clip):
    page = page_clip
    _select_testpg(page)
    _run_sql(page, 'select count(*) as total from customers')
    page.locator('#grid tbody tr').first.locator('td').first.click()
    from playwright.sync_api import expect
    expect(page.locator('#recordLinkBtn')).to_be_disabled()
    expect(page.get_by_role('status').filter(has_text='simple single-table SELECT')).to_be_visible()
    page.keyboard.press('Escape')
    _run_sql(page, 'select name from customers')
    page.locator('#grid tbody tr').first.locator('td').first.click()
    expect(page.get_by_role('status').filter(has_text='primary or unique key')).to_be_visible()
    page.keyboard.press('Escape')
    page.route('**/api/record-link', lambda route: route.fulfill(json={'reason': 'metadata_unavailable'}))
    _run_sql(page, 'select * from customers')
    page.locator('#grid tbody tr').first.locator('td').first.click()
    expect(page.get_by_role('status').filter(has_text='Could not verify')).to_be_visible()
    expect(page.locator('#recordLinkBtn')).to_be_disabled()


def test_row_record_link_ordinary_string_key_omits_escape_prefix(page_clip, pg_exec):
    page = page_clip
    rc, _, err = pg_exec('CREATE TABLE qy_record_link_strings (package_name text PRIMARY KEY); '
                        "INSERT INTO qy_record_link_strings VALUES ('jp.co.yahoo.android.news')")
    assert rc == 0, err
    try:
        _select_testpg(page)
        _run_sql(page, "select * from qy_record_link_strings where 'union,a;(select)' = 'union,a;(select)'")
        page.locator('#grid tbody tr').first.locator('td').first.click()
        from playwright.sync_api import expect
        expect(page.locator('#recordLinkBtn')).to_be_enabled()
        page.locator('#recordLinkBtn').click()
        page.wait_for_function("navigator.clipboard.readText().then(s => s.includes('sql='))")
        params = parse_qs(urlparse(page.evaluate('navigator.clipboard.readText()')).query)
        assert params['sql'] == ['SELECT * FROM "qy_record_link_strings" '
                                 'WHERE "package_name" = \'jp.co.yahoo.android.news\';']
    finally:
        pg_exec('DROP TABLE qy_record_link_strings')


# SQLite's browser coverage uses real, separate files for each environment and
# must remain runnable on machines without a Postgres server or Docker.
def _select_sqlite(page):
    page.locator('.dbrow[data-db="notes"]').click()
    page.locator('#tbl-panel [data-t="entries"]').wait_for()


@pytest.fixture()
def page_registered_providers(_pw_browser, tmp_path, monkeypatch):
    from conftest import _rust_binary
    binary = _rust_binary()
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    helper = tmp_path / "provider.py"
    helper.write_text('''
import json
import sys

provider = sys.argv[1]
request = json.load(sys.stdin)
assert request["version"] == 1
assert request["provider"]["id"] == provider
assert request["provider"]["owner"] == "alice"
path = request["path"]
if path == "/identity":
    value = {"id": "alice"}
elif path == "/api/platform":
    value = {"principal": {"id": "alice"}, "resources": [{
        "id": "shared-notes", "project": "Demo", "db": "notes", "env": "dev",
        "engine": "sqlite", "production": True,
    }]}
elif path == "/api/tables":
    assert dict(request["pairs"])["resourceId"] == "shared-notes"
    value = {"engine": "sqlite", "tables": [provider + "_entries"], "capped": False}
elif path == "/api/health":
    value = {"ok": True}
elif path == "/api/query":
    assert request["body"]["resourceId"] == "shared-notes"
    value = {"columns": [{"name": "note", "type": None}], "rows": [{"note": provider}],
             "rowCount": 1, "truncated": False, "elapsedMs": 1, "engine": "sqlite",
             "sql": request["body"]["sql"], "downloadBytes": 16, "sizeIsEstimated": False}
else:
    raise AssertionError(path)
print(json.dumps({"value": value}))
''', encoding="utf-8")
    config = tmp_path / "config.toml"
    for provider, label in [("alpha", "Alpha Cloud"), ("beta", "Beta Cloud")]:
        result = subprocess.run([
            binary, "--config", str(config), "provider", "register", "--id", provider,
            "--label", label, "--origin", "https://provider.example", "--profile", "dev",
            "--owner", "alice", "--executable", sys.executable, "--", str(helper), provider,
        ], check=True, capture_output=True, text=True, timeout=10)
        assert json.loads(result.stdout) == {"registered": 1}

    with sqlite3.connect(tmp_path / "notes.db") as db:
        db.executescript("CREATE TABLE entries(note TEXT); INSERT INTO entries VALUES ('local row');")
    connections = '[notes_dev]\ndb="notes"\nenv="dev"\ngroup="Demo"\nurl="sqlite:///notes.db"\n'
    with _running_gui(tmp_path, connections_toml=connections, federated_launch=True) as launch_url:
        ctx, page = _mk_page(_pw_browser, launch_url)
        try:
            yield page
        finally:
            ctx.close()


def test_registered_providers_keep_same_name_database_routes_separate(page_registered_providers):
    from playwright.sync_api import expect

    page = page_registered_providers
    expect(page.locator('#side .sidebar-tree .grp')).to_have_count(3)
    _select_sqlite(page)
    _run_sql(page, "SELECT note FROM entries")
    expect(page.locator('#grid td[data-v="local row"]')).to_be_visible()

    for provider, label in [("alpha", "Alpha Cloud"), ("beta", "Beta Cloud")]:
        group = page.locator("[data-grp]", has_text=label).locator("..")
        group.locator(".dbrow", has_text="notes").click()
        expect(page.locator("#esw .cloud-source-badge")).to_contain_text(label)
        expect(page.locator(f'#tbl-panel [data-t="{provider}_entries"]')).to_be_visible()
        _run_sql(page, "SELECT 'marker' AS note")
        expect(page.locator(f'#grid td[data-v="{provider}"]')).to_be_visible()


def _route_native_cloud_catalog(page, cloud_status, *, configured_dev=True):
    def catalog(route):
        data = route.fetch().json()
        data["cloudStatus"] = cloud_status["value"]
        notes = next(item for group in data["groups"] for item in group["items"] if item["db"] == "notes")
        if not configured_dev:
            notes["envs"] = [env for env in notes["envs"] if env["env"] != "dev"]
        if cloud_status["value"] == "connected":
            notes["envs"].append({
                "env": "cloud:notes-dev", "display_env": "dev", "source": "cloud",
                "key": "cloud:notes-dev", "resourceId": "notes-dev", "engine": "sqlite",
                "region": None, "ssh": False, "proxied": False, "production": True,
            })
        route.fulfill(json=data)

    page.route("**/api/connections", catalog)


def test_native_cloud_only_row_shares_workspace_group_and_shows_source(page_sqlite):
    from playwright.sync_api import expect

    page = page_sqlite
    target = 'f:' + 'a' * 64
    cloud_env = 'cloud:' + target
    cloud_db = 'cloud-db:preview-notes'

    def catalog(route):
        data = route.fetch().json()
        group = next(group for group in data['groups'] if any(item['db'] == 'notes' for item in group['items']))
        group['group'] = 'YIMINLAB'
        group['items'].append({
            'db': cloud_db, 'label': 'notes', 'engine': 'sqlite', 'is_env_set': True,
            'envs': [{'env': cloud_env, 'display_env': 'dev', 'source': 'cloud',
                      'resourceId': target, 'targetId': target, 'key': target,
                      'engine': 'sqlite', 'production': True, 'region': None,
                      'ssh': False, 'proxied': False}],
        })
        route.fulfill(json={**data, 'groups': [group], 'cloudStatus': 'connected'})

    page.route('**/api/connections', catalog)
    page.route('**/api/health?*', lambda route: route.fulfill(json={'ok': True}))
    page.reload(wait_until='networkidle')
    headings = page.locator('#side .sidebar-tree .grp')
    expect(headings).to_have_count(1)
    expect(headings).to_contain_text('YIMINLAB')
    group = headings.locator('xpath=..')
    local = group.locator('.dbrow[data-db="notes"]')
    cloud = group.locator(f'.dbrow[data-db="{cloud_db}"]')
    expect(local.locator('.db-name')).to_have_text('notes')
    expect(cloud.locator('.db-name')).to_have_text('notes')
    expect(local.locator('.cloud-source-badge')).to_have_count(0)
    expect(cloud.locator('.cloud-source-badge')).to_have_text('Cloud')
    page.locator('.vg-lang-switch').click()
    expect(cloud.locator('.cloud-source-badge')).to_have_text('云端')


def test_native_cloud_source_separates_same_name_targets_and_cancel(page_sqlite):
    from playwright.sync_api import expect

    page = page_sqlite
    _route_native_cloud_catalog(page, {"value": "connected"})
    queries = []
    held_queries = []
    cancellations = []

    def query(route):
        body = route.request.post_data_json
        queries.append(body)
        if body["env"] != "cloud:notes-dev":
            route.continue_()
        elif "hold_query" in body["sql"]:
            held_queries.append(route)
        else:
            route.fulfill(json={
                "columns": [{"name": "note", "type": None}], "rows": [{"note": "cloud reply"}],
                "rowCount": 1, "truncated": False, "elapsedMs": 1, "engine": "sqlite",
                "sql": body["sql"], "downloadBytes": 32, "sizeIsEstimated": False,
            })

    def cancel(route):
        cancellations.append(route.request.post_data_json)
        route.fulfill(json={"cancelled": True})

    def tables(route):
        if parse_qs(urlparse(route.request.url).query).get("env") == ["cloud:notes-dev"]:
            route.fulfill(json={"engine": "sqlite", "tables": ["cloud_entries"], "capped": False})
        else:
            route.continue_()

    def conninfo(route):
        if parse_qs(urlparse(route.request.url).query).get("env") == ["cloud:notes-dev"]:
            route.fulfill(json={"engine": "sqlite"})
        else:
            route.continue_()

    def health(route):
        if parse_qs(urlparse(route.request.url).query).get("env") == ["cloud:notes-dev"]:
            route.fulfill(json={"ok": True})
        else:
            route.continue_()

    page.route("**/api/query", query)
    page.route("**/api/cancel", cancel)
    page.route("**/api/tables?*", tables)
    page.route("**/api/conninfo?*", conninfo)
    page.route("**/api/health?*", health)
    page.reload(wait_until="networkidle")
    _select_sqlite(page)
    local = page.locator('#esw [data-env="dev"]')
    cloud = page.locator('#esw [data-env="cloud:notes-dev"]')
    expect(local).to_have_text("dev")
    expect(cloud.locator(".cloud-source-badge")).to_have_text("Cloud")
    expect(page.locator("#wsBtn")).to_be_visible()
    expect(page.locator("#kaBadge")).to_be_visible()
    expect(page.get_by_test_id("cloud-status")).to_have_text("Cloud: connected")
    expect(page.get_by_test_id("assistant-open")).to_be_enabled()
    _run_sql(page, "select note from entries where id = 1")
    expect(page.locator('#grid td[data-v="dev note 1"]')).to_be_visible()

    cloud.click()
    expect(page.get_by_test_id("assistant-open")).to_be_disabled()
    expect(page.get_by_test_id("assistant-open")).to_have_attribute(
        "title", "The local SQL assistant is available for locally configured connections.")
    expect(page.locator('#tbl-panel [data-t="cloud_entries"]')).to_be_visible()
    expect(page.locator("#runModeBtn")).to_have_attribute("data-auto", "false")
    assert len(queries) == 1
    _run_sql(page, "select 'cloud reply' as note")
    expect(page.locator('#grid td[data-v="cloud reply"]')).to_be_visible()
    expect(page.locator("#statusTarget")).to_contain_text("@dev · Cloud")
    page.locator("#ciBtn").click()
    expect(page.locator("#cibody")).to_contain_text("This connection is managed on the server.")
    expect(page.locator("#ciEye, #ciCopy, #ciUp, #ciSync")).to_have_count(0)
    page.keyboard.press("Escape")

    _set_sql(page, "select 'hold_query' as note")
    page.locator("#runBtn").click()
    cancel_button = page.get_by_test_id("cancel-platform-query")
    expect(cancel_button).to_be_visible()
    cancel_button.click()
    expect(cancel_button).to_have_count(0)
    assert [body["env"] for body in queries] == ["dev", "cloud:notes-dev", "cloud:notes-dev"]
    assert cancellations == [{"db": "notes", "env": "cloud:notes-dev", "requestId": queries[-1]["requestId"]}]
    held_queries[0].fulfill(json={
        "columns": [{"name": "note", "type": None}], "rows": [{"note": "cancelled response"}],
        "rowCount": 1, "truncated": False, "elapsedMs": 1, "engine": "sqlite",
        "sql": queries[-1]["sql"], "downloadBytes": 32, "sizeIsEstimated": False,
    })
    expect(page.locator('#grid td[data-v="cloud reply"]')).to_be_visible()
    local.click()
    expect(page.locator("#sql")).to_have_value("select note from entries where id = 1")
    expect(page.locator('#grid td[data-v="dev note 1"]')).to_be_visible()
    assert len(queries) == 3


def test_native_cloud_outage_preserves_drafts_and_local_queries(page_sqlite):
    from playwright.sync_api import expect

    page = page_sqlite
    cloud_status = {"value": "connected"}
    _route_native_cloud_catalog(page, cloud_status, configured_dev=False)
    queries = []
    page.on("request", lambda request: queries.append(request.post_data_json)
            if request.method == "POST" and request.url.endswith("/api/query") else None)
    page.route("**/api/tables?*cloud%3Anotes-dev*", lambda route: route.fulfill(
        json={"engine": "sqlite", "tables": ["cloud_entries"], "capped": False}))
    page.reload(wait_until="networkidle")
    _select_sqlite(page)
    expect(page.locator('#esw .ep.on')).to_have_attribute("data-env", "local")
    cloud = page.locator('#esw [data-env="cloud:notes-dev"]')
    cloud.click()
    expect(page.locator('#tbl-panel [data-t="cloud_entries"]')).to_be_visible()
    _set_sql(page, "select 'keep cloud draft' as note")

    cloud_status["value"] = "unavailable"
    page.evaluate("window.dispatchEvent(new Event('focus'))")
    expect(page.get_by_test_id("cloud-status")).to_have_text("Cloud: unavailable")
    expect(cloud).to_have_count(0)
    expect(page.locator("#sql")).to_have_value("select 'keep cloud draft' as note")
    assert not queries

    _select_sqlite(page)
    _run_sql(page, "select note from entries where id = 1")
    expect(page.locator('#grid td[data-v="local note 1"]')).to_be_visible()
    assert [request["env"] for request in queries] == ["local"]
    cloud_status["value"] = "connected"
    page.evaluate("window.dispatchEvent(new Event('focus'))")
    expect(cloud).to_be_visible()
    cloud.click()
    expect(page.locator("#sql")).to_have_value("select 'keep cloud draft' as note")
    assert len(queries) == 1


def test_federated_account_change_keeps_local_result_and_rejects_old_inflight_result(page_sqlite):
    from playwright.sync_api import expect

    page = page_sqlite
    owner = {'value': 'Alice'}
    linked = {'value': False}
    routes = {'Alice': 'cloud:f:' + 'a' * 64, 'Bob': 'cloud:f:' + 'b' * 64}
    cloud_rows = {account: f'cloud-db:{account.lower()}-remote-notes' for account in routes}
    held = []
    remote_queries = []

    def catalog(route):
        data = route.fetch().json()
        data['cloudStatus'] = 'connected'
        group = next(group for group in data['groups'] if any(item['db'] == 'notes' for item in group['items']))
        notes = next(item for item in group['items'] if item['db'] == 'notes')
        account = owner['value']
        target = routes[account]
        env = {
            'env': target, 'display_env': 'dev', 'source': 'cloud', 'key': target, 'targetId': target[6:],
            'providerLabel': 'YLab ' + account, 'sourceStatus': 'connected', 'production': True,
            'engine': 'sqlite', 'region': None, 'ssh': False, 'proxied': False,
        }
        if account == 'Alice' and linked['value']:
            env['associatedTargetId'] = next(local.get('targetId') for local in notes['envs'] if local['env'] == 'dev')
            notes['envs'].append(env)
        else:
            group['items'].append({'db': cloud_rows[account], 'label': 'remote_notes', 'engine': 'sqlite',
                                   'is_env_set': True, 'envs': [env]})
        route.fulfill(json=data)

    def result(sql, note):
        return {'columns': [{'name': 'note', 'type': None}], 'rows': [{'note': note}], 'rowCount': 1,
                'truncated': False, 'elapsedMs': 1, 'engine': 'sqlite', 'sql': sql,
                'downloadBytes': 32, 'sizeIsEstimated': False}

    def query(route):
        body = route.request.post_data_json
        if body['env'] not in routes.values():
            route.continue_()
            return
        remote_queries.append(body['env'])
        if 'late_alice' in body['sql']:
            held.append(route)
        else:
            route.fulfill(json=result(body['sql'], 'private Alice result'))

    def tables(route):
        env = parse_qs(urlparse(route.request.url).query).get('env', [None])[0]
        if env in routes.values():
            route.fulfill(json={'engine': 'sqlite', 'tables': ['cloud_entries'], 'capped': False})
        else:
            route.continue_()

    page.route('**/api/connections', catalog)
    page.route('**/api/health?*', lambda route: route.fulfill(json={'ok': True}))
    page.route('**/api/query', query)
    page.route('**/api/tables?*', tables)
    page.reload(wait_until='domcontentloaded')
    _select_sqlite(page)
    _run_sql(page, 'select note from entries where id = 1')
    expect(page.locator('#grid td[data-v="dev note 1"]')).to_be_visible()

    alice_row = page.locator(f'.dbrow[data-db="{cloud_rows["Alice"]}"]')
    alice_row.click()
    expect(page.locator('#qtitle')).to_have_text('remote_notes')
    _run_sql(page, "select 'private Alice history' as note")
    expect(page.locator('#grid td[data-v="private Alice result"]')).to_be_visible()
    draft = 'select 1 as late_alice_private_draft'
    _set_sql(page, draft)

    linked['value'] = True
    page.evaluate("window.dispatchEvent(new Event('focus'))")
    expect(alice_row).to_have_count(0)
    expect(page.locator('#qtitle')).to_have_text('notes')
    alice = page.locator(f'#esw [data-env="{routes["Alice"]}"]')
    expect(alice).to_have_attribute('aria-pressed', 'true')
    expect(alice.locator('.cloud-source-badge')).to_have_text('YLab Alice')
    expect(page.locator('#sql')).to_have_value(draft)
    expect(page.locator('#grid td[data-v="private Alice result"]')).to_be_visible()
    assert remote_queries == [routes['Alice']]

    page.locator('#runBtn').click()
    expect(page.locator('#grid .spin')).to_be_visible()

    owner['value'] = 'Bob'
    page.evaluate("window.dispatchEvent(new Event('focus'))")
    expect(alice).to_have_count(0)
    expect(page.locator(f'.dbrow[data-db="{cloud_rows["Bob"]}"] .cloud-source-badge')).to_have_text('Cloud')
    expect(page.locator('#sql')).to_have_value('select note from entries where id = 1')
    expect(page.locator('#grid td[data-v="dev note 1"]')).to_be_visible()
    page.locator('#histBtn').click()
    expect(page.get_by_text('private Alice history', exact=False)).to_have_count(0)
    page.keyboard.press('Escape')

    owner['value'] = 'Alice'
    page.evaluate("window.dispatchEvent(new Event('focus'))")
    expect(alice).to_be_visible()
    alice.click()
    expect(page.locator('#sql')).to_have_value(draft)
    assert len(held) == 1
    held[0].fulfill(json=result(draft, 'late private result'))
    expect(page.locator('#grid td[data-v="private Alice result"]')).to_be_visible()
    expect(page.locator('#grid td[data-v="late private result"]')).to_have_count(0)
    assert remote_queries == [routes['Alice'], routes['Alice']]


def test_sqlite_browse_structure_quoted_tables_and_file_info(page_sqlite, tmp_path):
    page = page_sqlite
    _select_sqlite(page)
    assert page.locator('.dbrow[data-db="notes"] .vg-engine-tag').inner_text() == 'sqlite'
    assert page.locator('#esw .ep').evaluate_all('(els) => els.map(el => el.dataset.env)') == ['local', 'dev', 'prod']
    assert page.locator('#tbl-panel [data-t="recent_entries"]').is_visible()
    _set_sql(page, 'select 999 as keep_my_draft')
    page.locator('#tbl-panel [data-t="order"]').click()
    page.locator('#grid td[data-v="dev reserved"]').wait_for()
    assert page.locator('#sql').input_value() == 'select * from "order"'
    assert page.evaluate("JSON.parse(localStorage.qy_tabs).some(tab => tab.sql === 'select 999 as keep_my_draft')")
    page.locator('#tbl-panel [data-t="daily.events"]').click()
    page.locator('#grid td[data-v="dev dotted"]').wait_for()
    assert page.locator('#sql').input_value() == 'select * from "daily.events"'
    page.locator('#tbl-panel [data-t="daily.events"]').dblclick()
    page.locator('#structbox .cirow').first.wait_for()
    structure = page.locator('#structbox').inner_text()
    assert 'INTEGER' in structure and 'TEXT' in structure and 'note' in structure
    page.keyboard.press('Escape')
    page.locator('#ciBtn').click()
    page.locator('#cihealth.ok').wait_for()
    assert str((tmp_path / 'notes-dev.db').resolve()) in page.locator('#cibody').inner_text()
    assert page.locator('#ciUp, #ciSync').count() == 0
    assert 'host' not in page.locator('#cibody .cik').all_inner_texts()
    page.keyboard.press('Escape')
    # SQLite must not offer a Docker local environment even without a local sibling.
    page.locator('.dbrow[data-db="archive"]').click()
    page.locator('#ciBtn').click()
    page.locator('#cihealth.ok').wait_for()
    assert page.locator('#ciUp, #ciSync').count() == 0


def test_sqlite_load_more_sort_export_and_tab_restore(page_sqlite):
    from playwright.sync_api import expect

    page = page_sqlite
    _select_sqlite(page)
    page.select_option('#maxRows', '100')
    _run_sql(page, 'select * from entries order by id')
    expect(page.locator('#grid tbody tr')).to_have_count(100)
    page.locator('#grid th[data-i="0"]').click()
    page.locator('#grid th[data-i="0"]').click()
    page.locator('#loadMoreBtn').click()
    expect(page.locator('#grid tbody tr')).to_have_count(200)
    assert _col_values(page)[0] == '200'
    page.locator('#loadMoreBtn').click()
    expect(page.locator('#grid tbody tr')).to_have_count(250)
    assert _col_values(page) == [str(i) for i in range(250, 0, -1)]
    assert page.locator('#loadMoreBtn').count() == 0
    first_tab = page.locator('.tab[aria-selected="true"]').get_attribute('data-i')
    page.locator('#tabAdd').click()
    _run_sql(page, "select 'another tab' as note")
    page.locator('#grid td[data-v="another tab"]').wait_for()
    page.locator(f'.tab[data-i="{first_tab}"]').click()
    expect(page.locator('#grid tbody tr')).to_have_count(250)
    with page.expect_download() as download:
        page.locator('#jsonBtn').click()
    rows = json.loads(download.value.path().read_text(encoding='utf-8'))
    assert len(rows) == 250 and rows[0] == {'id': 1, 'note': 'dev note 1'}
    with page.expect_download() as download:
        page.locator('#csvBtn').click()
    csv = download.value.path().read_text(encoding='utf-8-sig')
    assert 'id,note' in csv and '250,dev note 250' in csv and 'another tab' not in csv
    page.reload(wait_until='networkidle')
    expect(page.locator('#grid tbody tr')).to_have_count(250)
    assert page.locator('#sql').input_value() == 'select * from entries order by id'


def test_sqlite_stale_tab_refresh_and_query_time(page_sqlite, tmp_path):
    import sqlite3
    from contextlib import closing
    from datetime import datetime, timedelta, timezone

    from playwright.sync_api import expect

    page = page_sqlite
    _select_sqlite(page)
    start = datetime(2026, 11, 26, 6, tzinfo=timezone.utc)
    stamp = page.locator('#statusQueriedAt')
    refresh = page.locator('#resultRefreshAge')

    def set_age(hours):
        now = start + timedelta(hours=hours)
        page.clock.set_fixed_time(now)
        return now.isoformat(timespec='milliseconds').replace('+00:00', 'Z')

    def is_query(req):
        return req.method == 'POST' and req.url.endswith('/api/query')

    requests = []
    page.on('request', lambda req: requests.append(req.post_data_json['sql']) if is_query(req) else None)
    first = set_age(0)
    sql = 'select note from entries where id = 1'
    _run_sql(page, sql)
    expect(stamp).to_have_attribute('datetime', first)
    expect(stamp).to_have_text('Queried just now')
    expect(stamp).to_have_attribute('title', re.compile(r'^Queried .*2026'))
    expect(refresh).to_have_value('24')
    refresh.select_option('1')
    first_tab = page.locator('.tab[aria-selected="true"]').get_attribute('data-i')

    page.evaluate("window.dispatchEvent(new Event('focus'))")
    assert requests == [sql]
    with closing(sqlite3.connect(tmp_path / 'notes-dev.db')) as db, db:
        db.execute("update entries set note = 'refreshed note' where id = 1")
    second = set_age(2)
    with page.expect_request(is_query):
        page.evaluate("window.dispatchEvent(new Event('focus'))")
    expect(stamp).to_have_attribute('datetime', second)
    expect(page.locator('#grid td[data-v="refreshed note"]')).to_be_visible()

    page.locator('#tabAdd').click()
    _run_sql(page, "select 'another tab' as note")
    expect(page.locator('#grid td[data-v="another tab"]')).to_be_visible()
    expect(refresh).to_have_value('24')
    third = set_age(4)
    with page.expect_request(is_query):
        page.locator(f'.tab[data-i="{first_tab}"]').click()
    expect(stamp).to_have_attribute('datetime', third)
    assert requests[-1] == sql
    expect(refresh).to_have_value('1')

    fourth = set_age(6)
    with page.expect_request(is_query):
        page.reload()
    expect(stamp).to_have_attribute('datetime', fourth)
    expect(refresh).to_have_value('1')

    count = len(requests)
    set_age(8)
    draft = 'select 42 as draft'
    _set_sql(page, draft)
    page.evaluate("window.dispatchEvent(new Event('focus'))")
    expect(stamp).to_have_attribute('datetime', fourth)
    assert page.locator('#sql').input_value() == draft
    assert len(requests) == count

    _set_sql(page, sql)
    _choose_run_mode(page, False)
    page.reload(wait_until='networkidle')
    expect(stamp).to_have_attribute('datetime', fourth)
    assert len(requests) == count

    refresh.select_option('0')
    _choose_run_mode(page, True)
    page.reload(wait_until='networkidle')
    expect(refresh).to_have_value('0')
    expect(stamp).to_have_attribute('datetime', fourth)
    assert len(requests) == count


def test_sqlite_query_time_advances_without_rerunning(page_sqlite):
    from datetime import datetime, timezone

    from playwright.sync_api import expect

    page = page_sqlite
    _select_sqlite(page)
    start = datetime(2026, 11, 26, 6, tzinfo=timezone.utc)
    page.clock.install(time=start)
    _run_sql(page, 'select 1 as v')
    stamp = page.locator('#statusQueriedAt')
    expect(stamp).to_have_text('Queried just now')
    original = stamp.get_attribute('datetime')
    exact = stamp.get_attribute('title')
    page.clock.fast_forward(2 * 60_000 + 1000)
    expect(stamp).to_have_text('Queried 2 minutes ago')
    page.clock.fast_forward(60 * 60_000)
    expect(stamp).to_have_text('Queried 1 hour ago')
    page.clock.fast_forward(24 * 60 * 60_000)
    expect(stamp).to_have_text(exact)
    expect(stamp).to_have_attribute('datetime', original)


def test_sqlite_environment_files_and_production_autorun(page_sqlite):
    page = page_sqlite
    _select_sqlite(page)
    _run_sql(page, 'select note from entries where id = 1')
    page.locator('#grid td[data-v="dev note 1"]').wait_for()
    page.locator('#esw .ep[data-env="local"]').click()
    page.locator('#grid td[data-v="local note 1"]').wait_for()
    requests = []
    page.on('request', lambda req: requests.append(req.post_data_json)
            if req.method == 'POST' and req.url.endswith('/api/query') else None)
    page.locator('#esw .ep[data-env="prod"]').click()
    page.locator('#prodBadge').wait_for()
    _assert_run_mode(page, False)
    assert not requests
    assert page.locator('#grid td[data-v="local note 1"]').count() == 0
    _choose_run_mode(page, True)
    assert not requests
    page.locator('#runBtn').click()
    page.locator('#grid td[data-v="prod note 1"]').wait_for()
    assert requests[-1]['env'] == 'prod'
    page.locator('#esw .ep[data-env="dev"]').click()
    page.locator('#grid td[data-v="dev note 1"]').wait_for()
    with page.expect_download() as download:
        page.locator('#jsonBtn').click()
    assert json.loads(download.value.path().read_text()) == [{'note': 'dev note 1'}]


def test_sqlite_explain_query_plan_and_gui_readonly(page_sqlite):
    page = page_sqlite
    _select_sqlite(page)
    requests = []
    page.on('request', lambda req: requests.append(req.post_data_json)
            if req.method == 'POST' and req.url.endswith('/api/query') else None)
    _set_sql(page, 'select * from entries where id = 1')
    page.locator('#expBtn').click()
    page.wait_for_function("document.querySelector('#grid table')?.innerText.includes('detail')")
    assert requests[-1]['sql'] == 'EXPLAIN QUERY PLAN select * from entries where id = 1'
    assert 'SEARCH entries' in page.locator('#grid').inner_text()
    assert page.locator('#loadMoreBtn').count() == 0
    _set_sql(page, 'EXPLAIN QUERY PLAN select * from entries')
    page.locator('#expBtn').click()
    page.wait_for_function("document.querySelector('#grid table')?.innerText.includes('SCAN entries')")
    assert requests[-1]['sql'] == 'EXPLAIN QUERY PLAN select * from entries'
    _run_sql(page, 'delete from entries')
    page.locator('#grid .err').wait_for()
    assert 'read-only' in page.locator('#grid .err').inner_text().lower()
    _run_sql(page, 'select count(*) as n from entries')
    page.locator('#grid td[data-v="250"]').wait_for()


def test_sqlite_latest_response_stays_on_origin_tab(page_sqlite):
    page = page_sqlite
    _select_sqlite(page)
    delayed = []
    page.route('**/api/query', lambda route: delayed.append(route)
               if 'slow_result' in route.request.post_data_json['sql'] else route.continue_())
    _set_sql(page, 'select 1 as slow_result')
    page.locator('#runBtn').click()
    page.wait_for_function("document.querySelector('#grid .spin') !== null")
    _set_sql(page, 'select 2 as newest_result')
    page.locator('#sql').press('ControlOrMeta+Enter')
    page.locator('#grid td[data-v="2"]').wait_for()
    assert delayed
    delayed.pop().continue_()
    page.wait_for_timeout(150)
    assert page.locator('#grid td[data-v="1"]').count() == 0
    assert page.locator('#grid td[data-v="2"]').count() == 1
    _set_sql(page, 'select 1 as slow_result')
    page.locator('#runBtn').click()
    page.wait_for_function("document.querySelector('#grid .spin') !== null")
    page.locator('#tabAdd').click()
    _run_sql(page, 'select 3 as another_tab')
    page.locator('#grid td[data-v="3"]').wait_for()
    delayed.pop().continue_()
    page.wait_for_function("JSON.parse(localStorage.qy_tabres).some(s => s?.res?.rows[0]?.slow_result === 1)")
    assert page.locator('#grid td[data-v="1"]').count() == 0
    page.locator('.tab[data-i="0"]').click()
    page.locator('#grid td[data-v="1"]').wait_for()


def test_sqlite_record_link_uses_producing_sql_and_selects_one_row(page_sqlite):
    from playwright.sync_api import expect

    page = page_sqlite
    page.context.grant_permissions(['clipboard-read', 'clipboard-write'])
    _select_sqlite(page)
    page.locator('#tbl-panel [data-t="entries"]').click()
    expect(page.locator('#grid tbody tr')).to_have_count(250)
    # The result retains the executed, automatically capped SELECT, even when
    # the editor now contains an unrelated draft.
    draft = 'select 999 as later_editor_draft'
    _set_sql(page, draft)
    record_requests, queries = [], []
    page.on('request', lambda req: record_requests.append(req.post_data_json)
            if req.method == 'POST' and req.url.endswith('/api/record-link') else None)
    page.on('request', lambda req: queries.append(req.post_data_json)
            if req.method == 'POST' and req.url.endswith('/api/query') else None)
    page.locator('#grid tbody tr').nth(1).locator('td').first.click()
    expect(page.locator('#recordLinkBtn')).to_be_enabled()
    assert record_requests[-1]['row'] == {'id': 2, 'note': 'dev note 2'}
    assert re.search(r'from\s+(?:"entries"|entries)(?:\s|$)', record_requests[-1]['sql'].lower())
    assert 'limit ' in record_requests[-1]['sql'].lower()
    assert draft not in record_requests[-1]['sql']
    page.locator('#recordLinkBtn').click()
    page.wait_for_function("navigator.clipboard.readText().then(s => s.includes('sql='))")
    params = parse_qs(urlparse(page.evaluate('navigator.clipboard.readText()')).query)
    assert params['db'] == ['notes'] and params['env'] == ['dev']
    assert params['table'] == ['entries']
    assert not queries
    assert page.locator('#sql').input_value() == draft
    response = page.request.post(page.url.split('/quarry/')[0] + '/api/query', data={
        'db': params['db'][0], 'env': params['env'][0], 'sql': params['sql'][0],
    })
    assert response.ok
    assert response.json()['rows'] == [{'id': 2, 'note': 'dev note 2'}]


def test_sqlite_pragma_load_more_does_not_repeat_first_page(page_sqlite):
    from playwright.sync_api import expect

    page = page_sqlite
    _select_sqlite(page)
    page.select_option('#maxRows', '100')
    _run_sql(page, 'PRAGMA table_info(wide_columns)')
    expect(page.locator('#grid tbody tr')).to_have_count(100)
    assert _col_values(page) == [str(i) for i in range(100)]
    page.locator('#loadMoreBtn').click()
    expect(page.locator('#grid tbody tr')).to_have_count(125)
    assert _col_values(page) == [str(i) for i in range(125)]
    assert page.locator('#loadMoreBtn').count() == 0


def test_sqlite_workspaces_resolve_same_relative_path_and_restore_own_results(page_sqlite_workspaces, tmp_path):
    from playwright.sync_api import expect

    page = page_sqlite_workspaces
    expect(page.locator('#ws')).to_contain_text('2 workspaces')
    requests = []
    page.on('request', lambda req: requests.append(req.post_data_json)
            if req.method == 'POST' and req.url.endswith('/api/query') else None)
    for owner in ('brain', 'yiminlab'):
        page.locator(f'.dbrow[data-db="{owner}_notes"]').click()
        page.locator('#tbl-panel [data-t="records"]').wait_for()
        assert page.locator('#sql').input_value() == ''
        assert page.locator('#grid tbody tr').count() == 0
        page.locator('#tbl-panel [data-t="records"]').click()
        page.locator(f'#grid td[data-v="{owner} own data"]').wait_for()
        expect(page.locator('#grid tbody tr')).to_have_count(1)
        page.locator('#ciBtn').click()
        page.locator('#cihealth.ok').wait_for()
        details = page.locator('#cibody').inner_text()
        assert str((tmp_path / owner / 'data' / 'local.db').resolve()) in details
        assert str((tmp_path / owner / 'connections.toml').resolve()) in details
        assert 'sqlite:///data/local.db' in details
        page.keyboard.press('Escape')
        if owner == 'brain':
            _set_sql(page, "select 'brain draft' as scratch")
    assert [(r['db'], r['env']) for r in requests] == [('brain_notes', 'local'), ('yiminlab_notes', 'local')]
    requests.clear()
    page.locator('.dbrow[data-db="brain_notes"]').click()
    page.locator('#grid td[data-v="brain own data"]').wait_for()
    assert page.locator('#sql').input_value() == "select 'brain draft' as scratch"
    with page.expect_download() as download:
        page.locator('#jsonBtn').click()
    assert download.value.suggested_filename == 'quarry-brain_notes.json'
    assert json.loads(download.value.path().read_text()) == [dict(id=1, owner='brain', note='brain own data')]
    page.reload(wait_until='networkidle')
    page.locator('#grid td[data-v="brain own data"]').wait_for()
    assert page.locator('#sql').input_value() == "select 'brain draft' as scratch"
    page.locator('.dbrow[data-db="yiminlab_notes"]').click()
    page.locator('#grid td[data-v="yiminlab own data"]').wait_for()
    assert page.locator('#sql').input_value() == 'select * from "records"'
    assert page.locator('#grid td[data-v="brain own data"]').count() == 0
    with page.expect_download() as download:
        page.locator('#csvBtn').click()
    assert download.value.suggested_filename == 'quarry-yiminlab_notes.csv'
    csv = download.value.path().read_text(encoding='utf-8-sig')
    assert 'yiminlab own data' in csv and 'brain' not in csv
    assert not requests  # Switching and reloading restored results, never executed drafts.
    tabs = page.evaluate('JSON.parse(localStorage.qy_tabs)')
    for owner in ('brain', 'yiminlab'):
        own_tabs = [tab for tab in tabs if tab['db'] == f'{owner}_notes']
        assert own_tabs and all(tab['workspace'] == str((tmp_path / owner).resolve()) for tab in own_tabs)


def test_duplicate_workspace_targets_are_selectable_and_survive_label_changes(page_sqlite_workspaces, tmp_path):
    from playwright.sync_api import expect

    page = page_sqlite_workspaces
    for owner in ('brain', 'yiminlab'):
        path = tmp_path / owner / 'connections.toml'
        path.write_text(path.read_text().replace(f'db = "{owner}_notes"', 'db = "notes"')
                        .replace(f'group = "{owner}"', 'group = "Shared"'))
    page.reload(wait_until='networkidle')
    requests = []
    page.on('request', lambda req: requests.append(req.post_data_json)
            if req.method == 'POST' and req.url.endswith('/api/query') else None)
    page.locator('.dbrow[data-db="notes"]').click()
    expect(page.locator('#runon')).to_have_text('Choose a workspace')
    expect(page.locator('#esw .ep.on')).to_have_count(0)
    assert not requests
    for owner in ('brain', 'yiminlab'):
        target = page.locator('#esw .ep').filter(has_text=str(tmp_path / owner))
        target.press('Enter')
        expect(target).to_have_class(re.compile(r'\bon\b'))
        expect(page.locator('#sql')).to_have_value('')
        _run_sql(page, 'select note from records')
        expect(page.locator(f'#grid td[data-v="{owner} own data"]')).to_be_visible()
    assert len(requests) == 2 and requests[0]['target'] != requests[1]['target']

    page.locator('#esw .ep').filter(has_text=str(tmp_path / 'brain')).click()
    _set_sql(page, 'select 7 as preserved_draft')
    path = tmp_path / 'brain' / 'connections.toml'
    path.write_text(path.read_text().replace('db = "notes"', 'db = "renamed_notes"'))
    page.reload(wait_until='networkidle')
    expect(page.locator('#qtitle')).to_have_text('renamed_notes')
    expect(page.locator('#sql')).to_have_value('select 7 as preserved_draft')
    expect(page.locator('#grid td[data-v="brain own data"]')).to_be_visible()
    assert len(requests) == 2


def test_saved_query_prefers_owner_over_same_name_selected_workspace(page_sqlite_workspaces, tmp_path):
    from playwright.sync_api import expect

    page = page_sqlite_workspaces
    for owner in ('brain', 'yiminlab'):
        path = tmp_path / owner / 'connections.toml'
        path.write_text(path.read_text().replace(f'db = "{owner}_notes"', 'db = "notes"')
                        .replace(f'group = "{owner}"', 'group = "Shared"'))
    (tmp_path / 'brain' / 'queries' / 'owned-notes.sql').write_text(
        '-- @name: owned-notes\n-- @db: notes\nselect note from records\n')
    page.reload(wait_until='networkidle')
    page.locator('.dbrow[data-db="notes"]').click()
    page.locator('#esw .ep').filter(has_text=str(tmp_path / 'yiminlab')).click()
    _run_sql(page, 'select note from records')
    expect(page.locator('#grid td[data-v="yiminlab own data"]')).to_be_visible()

    with page.expect_request(lambda req: req.method == 'POST' and req.url.endswith('/api/run')) as sent:
        page.locator('.qname[data-q="owned-notes"]').first.click()
    expect(page.locator('#grid td[data-v="brain own data"]')).to_be_visible()
    expect(page.locator('#esw .ep.on')).to_contain_text(str(tmp_path / 'brain'))
    assert sent.value.post_data_json['target'] == page.evaluate(
        "JSON.parse(localStorage.qy_tabs)[Number(localStorage.qy_ati)].targetId")


def test_sqlite_saved_query_parameters_do_not_persist_in_browser_storage(page_sqlite, tmp_path):
    import sqlite3
    from contextlib import closing

    from playwright.sync_api import expect

    page = page_sqlite
    private_token = 'sqlite-private-token-f9d0827c'
    # The parameter is only a predicate: the selected id proves substitution
    # worked without legitimately returning the private value in the result.
    with closing(sqlite3.connect(tmp_path / 'notes-dev.db')) as db, db:
        db.execute('CREATE TABLE private_tokens (id INTEGER PRIMARY KEY, token TEXT NOT NULL)')
        db.executemany('INSERT INTO private_tokens VALUES (?, ?)', [(1, 'other'), (42, private_token)])
    template = "SELECT id FROM private_tokens WHERE token = :'token'"
    (tmp_path / 'queries' / 'by-private-token.sql').write_text(
        '-- @name: by-private-token\n-- @db: notes_dev\n-- @param: token (text, required)\n'
        + template + '\n', encoding='utf-8')
    page.reload(wait_until='networkidle')
    saved_query = page.locator('.qname[data-q="by-private-token"]').first
    saved_query.click()
    page.locator('.modal input.pf[data-p="token"]').fill(private_token)
    page.keyboard.press('Enter')
    expect(page.locator('#grid tbody tr')).to_have_count(1)
    expect(page.locator('#grid td[data-v="42"]')).to_be_visible()
    assert page.locator('#sql').input_value() == template

    def assert_private_value_not_persisted():
        stored = page.evaluate("""Object.fromEntries(
            ['qy_tabres', 'qy_tabs', 'qy_hist'].map(key => [key, localStorage.getItem(key)]))""")
        for key, value in stored.items():
            assert private_token not in (value or ''), f'parameter value leaked into {key}'
        return stored

    stored = assert_private_value_not_persisted()
    result = next(item['res'] for item in json.loads(stored['qy_tabres']) if item)
    assert result['rows'] == [{'id': 42}]
    assert ":'token'" in result['sql']
    page.locator('#tabAdd').click()
    _run_sql(page, 'select 99 as other_tab')
    saved_query.click()
    expect(page.locator('#grid td[data-v="42"]')).to_be_visible()
    page.reload(wait_until='networkidle')
    expect(page.locator('#grid td[data-v="42"]')).to_be_visible()
    assert page.locator('#sql').input_value() == template
    assert_private_value_not_persisted()
    page.locator('.tab.on .x').click()  # Closing stashes the saved template in History.
    stored = assert_private_value_not_persisted()
    assert any(item['sql'] == template for item in json.loads(stored['qy_hist']))


# Workspace identity stays internal; URLs use the logical database and environment.
def test_quarry_path_tracks_connections_and_copied_links(page_sqlite_workspaces):
    page = page_sqlite_workspaces
    for name in ("brain", "yiminlab"):
        page.locator(f'.dbrow[data-db="{name}_notes"]').click()
        page.wait_for_function("name => location.pathname === '/quarry/' && new URL(location.href).searchParams.get('db') === name + '_notes'", arg=name)
        page.locator('#tbl-panel .tname[data-t="records"]').click()
        page.wait_for_selector("#grid table tbody tr")
    page.locator('.dbrow[data-db="brain_notes"]').click()
    page.wait_for_function("location.pathname === '/quarry/' && new URL(location.href).searchParams.get('db') === 'brain_notes'")
    assert "brain" in page.locator("#grid").inner_text()
    # The share action identifies the active database through query parameters.
    page.context.grant_permissions(["clipboard-read", "clipboard-write"])
    page.locator('#linkBtn').click()
    link = page.evaluate("navigator.clipboard.readText()")
    assert urlparse(link).path == "/quarry/"
    assert parse_qs(urlparse(link).query)["db"] == ["brain_notes"]
    page.reload(wait_until="networkidle")
    page.wait_for_selector('.dbrow.on[data-db="brain_notes"]')
    assert urlparse(page.url).path == "/quarry/"
    page.goto(link, wait_until="networkidle")
    page.wait_for_selector('#grid td[data-v="brain own data"]')
    assert urlparse(page.url).path == "/quarry/"


def test_quarry_focus_url_restores_table_without_running(page_sqlite_workspaces):
    page = page_sqlite_workspaces
    base = page.url.split("/quarry/")[0]
    queries = []
    page.on("request", lambda r: r.method == "POST" and "/api/query" in r.url and queries.append(r.url))
    page.goto(base + "/quarry/?db=yiminlab_notes&env=local&table=records", wait_until="networkidle")
    page.wait_for_function("document.querySelector('#sql').value === 'select * from \"records\"'")
    assert urlparse(page.url).path == "/quarry/"
    assert queries == []


class _LocalConversationStore:
    """Self-contained SQLite conversation store used by `_AssistantBrowserStub`
    to test browser assistant flows without calling a live LLM provider.

    Resolves `QUARRY_AI_HOME/history.sqlite3` dynamically on each call so tests
    can switch `QUARRY_AI_HOME` to share the native server's real history DB.
    """

    def __init__(self, default_path: Path):
        self._default_path = default_path

    @contextmanager
    def _connect(self):
        ai_home = os.environ.get("QUARRY_AI_HOME")
        path = (Path(ai_home) / "history.sqlite3") if ai_home else self._default_path
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(path)
        try:
            with conn:
                conn.execute("CREATE TABLE IF NOT EXISTS conversations (id TEXT PRIMARY KEY, document TEXT NOT NULL)")
                yield conn
        finally:
            conn.close()

    def _public(self, doc: dict) -> dict:
        return {k: v for k, v in doc.items() if not k.startswith("_")}

    def _load(self, db, cid: str) -> dict:
        row = db.execute("SELECT document FROM conversations WHERE id = ?", (cid,)).fetchone()
        if row is None:
            raise LookupError("Conversation not found")
        return json.loads(row[0])

    def _save(self, db, doc: dict) -> dict:
        doc["updatedAt"] = int(time.time() * 1000)
        db.execute("INSERT OR REPLACE INTO conversations VALUES (?, ?)",
                   (doc["id"], json.dumps(doc, ensure_ascii=False)))
        return self._public(doc)

    def create(self, *, db: str, env: str | None, workspace: str | None, sql: str,
               fingerprint: str, title: str | None = None) -> dict:
        import uuid
        doc = {
            "id": str(uuid.uuid4()), "title": (title or "SQL conversation")[:120],
            "db": db, "env": env, "workspace": workspace, "sql": sql,
            "revision": 0, "messages": [], "checkpoints": [], "_fingerprint": fingerprint,
        }
        with self._connect() as conn:
            return self._save(conn, doc)

    def get(self, cid: str) -> dict:
        with self._connect() as conn:
            return self._public(self._load(conn, cid))

    def list_conversations(self) -> list[dict]:
        with self._connect() as conn:
            docs = [json.loads(r[0]) for r in conn.execute("SELECT document FROM conversations")]
        return sorted(
            ({k: v for k, v in self._public(d).items() if k not in ("messages", "checkpoints")} for d in docs),
            key=lambda d: d["updatedAt"], reverse=True,
        )

    def update(self, cid: str, revision: int, sql: str) -> dict:
        with self._connect() as conn:
            doc = self._load(conn, cid)
            assert revision == doc["revision"], "revision conflict"
            if doc["sql"] != sql:
                doc["sql"] = sql
                doc["revision"] += 1
            return self._save(conn, doc)

    def append_message(self, cid: str, role: str, content: str, **extra) -> dict:
        import uuid
        msg = {"id": extra.get("id") or str(uuid.uuid4()), "role": role, "content": content}
        for key in ("sql", "status", "checkpointId", "requestId", "baseRevision"):
            if key in extra:
                msg[key] = extra[key]
        with self._connect() as conn:
            doc = self._load(conn, cid)
            if role == "user" and not any(m["role"] == "user" for m in doc["messages"]):
                title = extra.get("title") or content
                doc["title"] = " ".join(title.split())[:100] or "SQL conversation"
            doc["messages"].append(msg)
            return self._save(conn, doc)

    def apply(self, cid: str, revision: int, sql: str, message_id: str, *, explicit: bool = False) -> dict:
        import uuid
        with self._connect() as conn:
            doc = self._load(conn, cid)
            message = next((m for m in doc["messages"] if m["id"] == message_id), None)
            assert message and message["role"] == "assistant" and message.get("sql") == sql
            checkpoint = next(
                (cp for cp in doc["checkpoints"]
                 if cp["id"] == message.get("checkpointId") and cp["messageId"] == message_id and cp["afterSql"] == sql),
                None,
            )
            if checkpoint and doc["sql"] == sql:
                assert 0 <= revision <= doc["revision"]
                return self._public(doc)
            assert revision == doc["revision"], "revision conflict"
            if not explicit:
                assert message.get("baseRevision", revision) == revision
                assert not message.get("checkpointId")
            if doc["sql"] != sql:
                cp = {"id": str(uuid.uuid4()), "messageId": message_id,
                      "beforeSql": doc["sql"], "afterSql": sql, "createdAt": int(time.time() * 1000)}
                doc["checkpoints"].append(cp)
                doc["sql"] = sql
                doc["revision"] += 1
                message["checkpointId"] = cp["id"]
            return self._save(conn, doc)

    def restore(self, cid: str, revision: int, checkpoint_id: str) -> dict:
        import uuid
        with self._connect() as conn:
            doc = self._load(conn, cid)
            checkpoint = next((cp for cp in doc["checkpoints"] if cp["id"] == checkpoint_id), None)
            assert checkpoint
            target = checkpoint["beforeSql"]
            if doc["sql"] == target:
                assert 0 <= revision <= doc["revision"]
                return self._public(doc)
            assert revision == doc["revision"], "revision conflict"
            restoration = {"id": str(uuid.uuid4()), "beforeSql": doc["sql"],
                           "afterSql": target, "createdAt": int(time.time() * 1000)}
            checkpoint.setdefault("restorations", []).append(restoration)
            doc["sql"] = target
            doc["revision"] += 1
            doc["messages"].append({"id": restoration["id"], "role": "system",
                                    "content": "Previous SQL restored.",
                                    "restoredCheckpointId": checkpoint["id"]})
            return self._save(conn, doc)


# SQL-assistant browser coverage uses a local SQLite conversation store with a
# deterministic model boundary. It never calls a configured provider or needs
# PostgreSQL. API/schema/provider policies are covered in crates/quarry-assistant.
class _AssistantBrowserStub:
    def __init__(self, page, tmp_path, monkeypatch, *, configured=True):
        monkeypatch.setenv('QUARRY_AI_HOME', str(tmp_path / 'assistant-browser'))
        self.store = _LocalConversationStore(tmp_path / 'assistant-browser' / 'history.sqlite3')
        self.config_path = tmp_path / 'config.toml'
        self.page = page
        self.configured = configured
        self.requests = []
        self.preferences_requests = []
        self.chats = []
        self.pending = []
        self.hold = False
        self.proposal = None
        self.response = 'This query selects the requested columns from entries.'
        self.error = None
        self.close_without_done = False
        page.route('**/api/assistant/**', self._route)

    def _route(self, route):
        parsed = urlparse(route.request.url)
        path = parsed.path.removeprefix('/api/assistant/')
        data = route.request.post_data_json if route.request.method == 'POST' else {}
        if path == 'preferences':
            self.preferences_requests.append((route.request.method, data))
            return route.continue_()
        self.requests.append((path, data))
        if path == 'config':
            return route.fulfill(json={'configured': self.configured, 'model': 'fixture-model'})
        if path == 'conversations':
            if route.request.method == 'POST':
                doc = self.store.create(db=data['db'], env=data.get('env'),
                                        workspace=data.get('workspace'), sql=data.get('sql', ''),
                                        fingerprint='fixture-connection')
            elif parse_qs(parsed.query).get('id'):
                doc = self.store.get(parse_qs(parsed.query)['id'][0])
            else:
                doc = {'conversations': self.store.list_conversations()}
            return route.fulfill(json=doc)
        if path == 'conversations/update':
            return route.fulfill(json=self.store.update(data['id'], data['revision'], data['sql']))
        if path == 'conversations/apply':
            return route.fulfill(json=self.store.apply(
                data['id'], data['revision'], data['sql'], data['messageId'],
                explicit=data.get('explicit', False)))
        if path == 'conversations/restore':
            return route.fulfill(json=self.store.restore(data['id'], data['revision'], data['checkpointId']))
        if path == 'cancel':
            return route.fulfill(json={'cancelled': True})
        if path == 'chat':
            self.chats.append(data)
            if self.hold:
                self.pending.append(route)
                return
            return self.complete(route)
        raise AssertionError(f'Unexpected assistant API: {route.request.method} {path}')

    def events(self, data):
        ident = {'requestId': data['requestId'], 'conversationId': data['conversationId']}
        self.store.append_message(data['conversationId'], 'user', data['prompt'])
        events = [dict(ident, type='request'), dict(ident, type='text_delta', delta=self.response)]
        if self.error:
            return events + [dict(ident, type='error', error=self.error)]
        if self.close_without_done:
            return events
        extra = {'baseRevision': data['revision'], 'status': 'complete'}
        if self.proposal and not data.get('explain'):
            extra['sql'] = self.proposal
        doc = self.store.append_message(data['conversationId'], 'assistant', self.response, **extra)
        message = doc['messages'][-1]
        if 'sql' in message:
            events.append(dict(ident, type='sql_proposal', sql=message['sql'], messageId=message['id']))
        events.append(dict(ident, type='done', conversation=doc))
        return events

    def complete(self, route=None):
        route = route or self.pending.pop(0)
        events = self.events(route.request.post_data_json)
        route.fulfill(status=200, content_type='application/x-ndjson',
                      body=''.join(json.dumps(event) + '\n' for event in events))

    def wait_pending(self):
        deadline = time.monotonic() + 5
        while not self.pending and time.monotonic() < deadline:
            self.page.wait_for_timeout(10)
        assert len(self.pending) == 1


def _assistant_ready(page, tmp_path, monkeypatch, *, sql='SELECT id, note FROM entries LIMIT 10', configured=True):
    stub = _AssistantBrowserStub(page, tmp_path, monkeypatch, configured=configured)
    page.reload(wait_until='networkidle')
    _select_sqlite(page)
    _set_sql(page, sql)
    return stub


def _assistant_send(page, prompt):
    field = page.get_by_test_id('assistant-input')
    field.fill(prompt)
    field.press('Enter')


def _assistant_explain(page):
    field = page.get_by_test_id('assistant-input')
    field.focus()
    field.press('Tab')
    field.press('Enter')


def _assistant_query_requests(page):
    requests = []
    page.on('request', lambda req: requests.append(req.post_data_json)
            if req.method == 'POST' and urlparse(req.url).path in ('/api/query', '/api/run') else None)
    return requests


def _assistant_scrollbar_styles(page):
    return page.get_by_test_id('assistant-messages').evaluate('''el => {
      // Chromium's generic pseudo-element computed style omits :vertical.
      // Inspect that exact loaded rule while measuring the remaining chrome.
      let verticalTrackTop;
      const visit = rules => { for (const rule of rules) {
        if (rule.selectorText?.split(',').map(s => s.trim()).includes('.assistant-messages::-webkit-scrollbar-track:vertical'))
          verticalTrackTop = rule.style.marginTop;
        if (rule.cssRules) visit(rule.cssRules);
      }};
      for (const sheet of document.styleSheets) { try { visit(sheet.cssRules); } catch { /* Cross-origin styles. */ } }
      const thumb = getComputedStyle(el, '::-webkit-scrollbar-thumb');
      return {
        width: getComputedStyle(el, '::-webkit-scrollbar').width,
        trackTop: verticalTrackTop,
        thumb: thumb.backgroundColor,
        thumbBorderLeft: thumb.borderLeftWidth,
        thumbBorderRight: thumb.borderRightWidth,
        thumbBackgroundClip: thumb.backgroundClip,
        buttons: getComputedStyle(el, '::-webkit-scrollbar-button').display,
        standardWidth: getComputedStyle(el).scrollbarWidth,
        standardColor: getComputedStyle(el).scrollbarColor,
      };
    }''')


def _assistant_controlled_stream(page):
    """Deliver real incremental NDJSON chunks without calling a model."""
    page.evaluate('''() => {
      const original = window.fetch.bind(window);
      window.fetch = async (url, init) => {
        if (String(url).endsWith('/api/assistant/chat')) {
          window.__assistantRequest = JSON.parse(init.body);
          const stream = new ReadableStream({start(controller) { window.__assistantController = controller; }});
          return new Response(stream, {headers: {'Content-Type': 'application/x-ndjson'}});
        }
        return original(url, init);
      };
      window.__assistantChunk = events => window.__assistantController.enqueue(
        new TextEncoder().encode(events.map(event => JSON.stringify(event)).join('\\n') + '\\n'));
    }''')


_ASSISTANT_MARKDOWN = '''## **Query plan**

Read **only the requested rows** from `entries`.

- Select the identifier.
- Keep the note.

1. Filter recent records.
2. Sort by identifier.

> A code example is an explanation.

```sql
SELECT count(*), 3 FROM entries
WHERE note = 'sample' AND ready = true; -- Example
```

| Column | Meaning |
| --- | --- |
| id | Identifier |
| note | Entry text |

[SQL reference](https://www.sqlite.org/lang_select.html)
'''


def test_assistant_markdown_formats_reply_and_reopened_history_without_sql_changes(page_sqlite, tmp_path, monkeypatch):
    page = page_sqlite
    failed_requests = []
    page.on('requestfailed', lambda req: failed_requests.append((req.url, req.failure)))
    page.on('response', lambda response: failed_requests.append((response.url, response.status))
            if response.status >= 400 else None)
    stub = _assistant_ready(page, tmp_path, monkeypatch, sql='')
    stub.response = _ASSISTANT_MARKDOWN
    page.get_by_test_id('assistant-open').click()
    original = 'SELECT note FROM entries WHERE id = 17'
    _set_sql(page, original)
    queries = _assistant_query_requests(page)
    prompt = '**Keep this literal**\n\n`SELECT 1`\n\n# Not a heading'
    _assistant_send(page, prompt)
    markdown = page.locator('.assistant-message-assistant .assistant-markdown')

    def assert_reply():
        markdown.locator('h2').wait_for()
        assert markdown.locator('h2').inner_text() == 'Query plan'
        assert markdown.locator('p strong').inner_text() == 'only the requested rows'
        assert markdown.locator('p > code').inner_text() == 'entries'
        assert markdown.locator('ul > li').count() == 2
        assert markdown.locator('ol > li').count() == 2
        assert markdown.locator('blockquote').inner_text().strip() == 'A code example is an explanation.'
        code = markdown.locator('pre > code.language-sql')
        assert code.inner_text().strip() == "SELECT count(*), 3 FROM entries\nWHERE note = 'sample' AND ready = true; -- Example"
        assert code.locator('.hljs-keyword').count() >= 3
        assert code.locator('.hljs-string').inner_text() == "'sample'"
        assert code.locator('.hljs-number').inner_text() == '3'
        assert code.locator('.hljs-comment').inner_text() == '-- Example'
        assert markdown.locator('.assistant-table-scroll table th').all_text_contents() == ['Column', 'Meaning']
        assert markdown.locator('table tbody tr').count() == 2
        user = page.locator('.assistant-message-user')
        assert user.inner_text() == prompt
        assert user.locator('strong, code, h1, .assistant-markdown').count() == 0
        assert page.locator('#sql').input_value() == original
        assert page.get_by_test_id('assistant-apply').count() == 0
        assert page.get_by_test_id('assistant-restore').count() == 0
        assert queries == []

    assert_reply()
    conversation_id = stub.chats[0]['conversationId']
    system_text = '**System message stays literal** <b>unchanged</b>'
    stub.store.append_message(conversation_id, 'system', system_text)
    page.locator('.tab.on .x').click()
    page.locator('#queryEmptyState').wait_for()
    page.reload(wait_until='networkidle')
    try:
        page.locator('#histBtn').wait_for(timeout=5000)
    except Exception:
        page.screenshot(path=str(tmp_path / 'assistant-history-reload-failure.png'))
        print('History reload diagnostics:', json.dumps({
            'url': page.url, 'body': page.locator('body').inner_text(),
            'console': page._console_errors, 'requests': failed_requests,
        }))
        raise
    page.locator('#histBtn').click()
    page.get_by_test_id('history-conversations').click()
    page.get_by_test_id('conversation-item').first.click()
    assert_reply()
    system = page.locator('.assistant-message-system')
    assert system.inner_text() == system_text
    assert system.locator('strong, b, .assistant-markdown').count() == 0
    assert len(stub.chats) == 1
    page.screenshot(path=str(tmp_path / 'assistant-markdown-history.png'))


def test_assistant_markdown_blocks_html_unsafe_urls_and_remote_images(page_sqlite, tmp_path, monkeypatch):
    page = page_sqlite
    stub = _assistant_ready(page, tmp_path, monkeypatch, sql='')
    image_requests = []
    page.route('https://markdown-images.invalid/**', lambda route: (image_requests.append(route.request.url), route.abort()))
    page.evaluate('window.__markdownExecuted = false')
    stub.response = '''Safe **explanation**.

<script>window.__markdownExecuted = true</script>

<img src="https://markdown-images.invalid/raw.png" onerror="window.__markdownExecuted=true">

<iframe src="https://markdown-images.invalid/frame"></iframe>

[Unsafe script](javascript:alert%281%29)
[Unsafe data](data:text/html;base64,PHNjcmlwdD5hbGVydCgxKTwvc2NyaXB0Pg==)
[Local route](/api/query)
[Protocol relative](//markdown-images.invalid/link)

![Diagram description](https://markdown-images.invalid/model.png)

[SQL documentation](https://www.sqlite.org/lang_select.html)
[Email](mailto:reader@example.com)
'''
    page.get_by_test_id('assistant-open').click()
    _assistant_send(page, 'Explain this safely')
    markdown = page.locator('.assistant-message-assistant .assistant-markdown')
    markdown.get_by_text('Diagram description', exact=True).wait_for()
    assert markdown.locator('script, img, iframe').count() == 0
    assert page.evaluate('window.__markdownExecuted') is False
    assert image_requests == []
    assert markdown.locator('.assistant-image-alt').inner_text() == 'Diagram description'
    assert markdown.locator('a').count() == 2
    assert markdown.locator('a').evaluate_all("links => links.every(a => ['https:', 'mailto:'].includes(new URL(a.href).protocol) && a.target === '_blank' && a.relList.contains('noopener') && a.relList.contains('noreferrer'))")
    for label in ('Unsafe script', 'Unsafe data', 'Local route', 'Protocol relative'):
        assert markdown.get_by_text(label, exact=True).evaluate('el => el.tagName') == 'SPAN'
    assert page.locator('#sql').input_value() == ''


def test_assistant_markdown_stream_closes_fence_and_keeps_composer_fixed(page_sqlite, tmp_path, monkeypatch):
    page = page_sqlite
    stub = _assistant_ready(page, tmp_path, monkeypatch, sql='')
    page.get_by_test_id('assistant-open').click()
    queries = _assistant_query_requests(page)
    _assistant_controlled_stream(page)
    _assistant_send(page, 'Explain a long SQL example')
    page.wait_for_function('Boolean(window.__assistantRequest && window.__assistantController)')
    request = page.evaluate('window.__assistantRequest')
    ident = {key: request[key] for key in ('requestId', 'conversationId')}
    composer_before = page.get_by_test_id('assistant-input').bounding_box()
    first = '## Explanation\n\n**Read each step.**\n\n```sql\n' + '\n'.join(f'-- Step {i}: inspect columns' for i in range(35)) + '\nSELECT id'
    page.evaluate('events => window.__assistantChunk(events)', [dict(ident, type='request'), dict(ident, type='text_delta', delta=first)])
    stream = page.get_by_test_id('assistant-stream')
    stream.locator('pre code.language-sql').wait_for()
    assert stream.locator('h2').inner_text() == 'Explanation'
    assert stream.locator('pre code').inner_text().endswith('SELECT id\n')
    page.wait_for_function('''() => { const el = document.querySelector('[data-testid="assistant-messages"]');
      return el.scrollHeight > el.clientHeight && el.scrollHeight - el.scrollTop - el.clientHeight < 10; }''')
    tail = ' FROM entries;\n```\n\n> Read complete.\n\n- Keep the current editor SQL.\n'
    page.evaluate('''() => {
      const messages = document.querySelector('[data-testid="assistant-messages"]');
      const observer = new MutationObserver(() => {
        if (!messages.querySelector('blockquote')) return;
        observer.disconnect();
        // Deliver a scroll event queued by the previous pin after the tail grows.
        messages.dispatchEvent(new Event('scroll'));
      });
      observer.observe(messages, {childList: true, subtree: true});
    }''')
    page.evaluate('events => window.__assistantChunk(events)', [dict(ident, type='text_delta', delta=tail)])
    stream.locator('blockquote').wait_for()
    assert stream.locator('pre code').inner_text().endswith('SELECT id FROM entries;\n')
    stub.response = first + tail
    done = stub.events(request)[-1]
    page.evaluate('event => { window.__assistantChunk([event]); window.__assistantController.close(); }', done)
    stream.wait_for(state='detached')
    markdown = page.locator('.assistant-message-assistant .assistant-markdown')
    assert markdown.locator('blockquote').inner_text().strip() == 'Read complete.'
    assert markdown.locator('ul > li').count() == 1
    assert abs(page.get_by_test_id('assistant-input').bounding_box()['y'] - composer_before['y']) <= 2
    page.wait_for_function('''() => { const el = document.querySelector('[data-testid="assistant-messages"]');
      return el.scrollHeight - el.scrollTop - el.clientHeight < 10; }''')
    assert page.evaluate('window.scrollY') == 0
    assert page.locator('#sql').input_value() == ''
    assert queries == []


def test_assistant_markdown_wide_code_and_tables_scroll_inside_narrow_panel(page_sqlite, tmp_path, monkeypatch):
    page = page_sqlite
    page.set_viewport_size({'width': 1000, 'height': 800})
    stub = _assistant_ready(page, tmp_path, monkeypatch, sql='')
    stub.response = '## Wide examples\n\n```sql\nSELECT ' + ', '.join(f'column_{i}' for i in range(30)) + ' FROM entries;\n```\n\n'
    stub.response += '| Identifier | Source column with a long name | Destination column with a long name | Description |\n| --- | --- | --- | --- |\n| 1 | account_identifier | customer_identifier | Explain the relationship |\n'
    page.get_by_test_id('assistant-open').click()
    _assistant_send(page, 'Explain the columns')
    page.locator('.assistant-markdown table').wait_for()
    panel = page.get_by_test_id('assistant-panel')
    assert panel.bounding_box()['width'] < 340
    for selector in ('.assistant-markdown pre', '.assistant-table-scroll'):
        dimensions = page.locator(selector).evaluate('el => ({width:el.clientWidth, content:el.scrollWidth, overflow:getComputedStyle(el).overflowX})')
        assert dimensions['content'] > dimensions['width']
        assert dimensions['overflow'] == 'auto'
        assert page.locator(selector).evaluate('el => { el.scrollLeft = 80; return el.scrollLeft; }') > 0
    for selector in ('[data-testid="assistant-panel"]', '[data-testid="assistant-messages"]', '.assistant-markdown'):
        assert page.locator(selector).evaluate('el => el.scrollWidth <= el.clientWidth + 1'), selector
    assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth')
    page.screenshot(path=str(tmp_path / 'assistant-markdown-narrow.png'))


@pytest.mark.parametrize('viewport_width', [1280, 1000])
def test_assistant_layout_collapses_inside_editor_and_reopens(page_sqlite, tmp_path, monkeypatch, viewport_width):
    page = page_sqlite
    page.set_viewport_size({'width': viewport_width, 'height': 900})
    _assistant_ready(page, tmp_path, monkeypatch, configured=False)
    rail = page.get_by_test_id('assistant-open')
    editor = page.get_by_test_id('editor-workspace')
    rail_box, editor_box, grid_box = rail.bounding_box(), editor.bounding_box(), page.locator('#grid').bounding_box()
    assert rail.inner_text().strip() == 'SQL Assistant'
    assert rail.locator('i.ti-sparkles').count() == 1
    assert rail.get_attribute('aria-label') == 'Open SQL assistant'
    assert abs(rail_box['y'] - editor_box['y']) <= 2
    assert rail_box['y'] + rail_box['height'] <= editor_box['y'] + editor_box['height'] + 2
    assert rail_box['width'] == 32
    label_box = rail.locator('span').bounding_box()
    assert label_box['y'] >= rail_box['y']
    assert label_box['y'] + label_box['height'] <= rail_box['y'] + rail_box['height']
    assert abs(rail_box['x'] - editor_box['x']) <= 1
    assert rail_box['x'] + rail_box['width'] <= page.locator('.editor-input').bounding_box()['x']
    rail.click()
    panel = page.get_by_test_id('assistant-panel')
    panel.wait_for()
    expanded = editor.bounding_box()
    assert expanded['height'] > editor_box['height']
    assert page.locator('#grid').bounding_box()['height'] < grid_box['height']
    assert not rail.is_visible()
    assert panel.get_by_text('SQL Assistant', exact=True).count() == 0
    assert panel.get_by_text('Current SQL', exact=True).count() == 0
    assert panel.get_by_role('button', name=re.compile(r'Send|Maximize|Collapse', re.I)).count() == 0
    assert panel.get_by_test_id('assistant-input').is_visible()
    toolbar_box = page.locator('.toolbar').bounding_box()
    panel_box = panel.bounding_box()
    composer_box = page.get_by_test_id('assistant-input').bounding_box()
    panel_bottom = panel_box['y'] + panel_box['height']
    assert abs(panel_bottom - toolbar_box['y'] - toolbar_box['height']) <= 2
    assert abs(panel_box['x'] - expanded['x']) <= 1
    assert panel_box['x'] + panel_box['width'] <= toolbar_box['x']
    close = page.get_by_test_id('assistant-close')
    close_box = close.bounding_box()
    icon_box = close.locator('.ti-chevrons-left').bounding_box()
    assert abs(close_box['y'] - panel_box['y'] - 8) <= 1
    assert close_box['height'] == 26 and close_box['width'] == 22
    assert icon_box['width'] <= 16 and icon_box['height'] <= 16
    assert close.locator('i').evaluate('el => getComputedStyle(el).borderTopWidth') == '0px'
    divider_box = page.get_by_test_id('assistant-divider').bounding_box()
    assert divider_box['width'] == page.locator('#edresizer').bounding_box()['height'] == 6
    assert abs(close_box['x'] + close_box['width'] / 2 - divider_box['x'] - divider_box['width'] / 2) <= 1
    assert abs(icon_box['y'] + icon_box['height'] / 2 - close_box['y'] - close_box['height'] / 2) <= 1
    messages = page.get_by_test_id('assistant-messages')
    assert abs(messages.bounding_box()['y'] - panel_box['y']) <= 1
    assert abs(messages.bounding_box()['x'] + messages.bounding_box()['width'] - divider_box['x']) <= 1
    assert messages.evaluate('el => getComputedStyle(el).marginRight') == '0px'
    assert messages.evaluate('el => getComputedStyle(el).paddingTop') == '14px'
    content_box = page.locator('.assistant-empty').bounding_box()
    assert content_box['x'] + content_box['width'] <= close_box['x']
    sql_text_left = page.locator('#sql').evaluate('el => el.getBoundingClientRect().left + parseFloat(getComputedStyle(el).paddingLeft)')
    assert close_box['x'] + close_box['width'] <= sql_text_left
    assert composer_box['x'] + composer_box['width'] <= panel_box['x'] + panel_box['width']
    assert 0 <= panel_bottom - composer_box['y'] - composer_box['height'] <= 20
    for selector in ('#runBtn', '#fmtBtn', '#expBtn', '#csvBtn', '#jsonBtn', '#maxRows', '#histBtn', '#linkBtn'):
        box = page.locator(selector).bounding_box()
        assert box['x'] >= toolbar_box['x']
        assert box['x'] + box['width'] <= toolbar_box['x'] + toolbar_box['width'] + 1
        assert box['y'] + box['height'] <= panel_bottom
    assert page.locator('#grid').bounding_box()['y'] >= panel_bottom
    assert abs(page.locator('#grid').bounding_box()['width'] - expanded['width']) <= 2
    page.screenshot(path=str(tmp_path / 'assistant-expanded.png'))
    page.get_by_test_id('assistant-close').click()
    assert rail.is_visible()
    assert editor.bounding_box()['height'] <= 120
    toolbar_box = page.locator('.toolbar').bounding_box()
    assert abs(toolbar_box['x'] - editor.bounding_box()['x']) <= 2
    assert abs(toolbar_box['width'] - editor.bounding_box()['width']) <= 2
    assert page.locator('#grid').bounding_box()['height'] >= grid_box['height'] - 2
    page.screenshot(path=str(tmp_path / 'assistant-collapsed.png'))
    print('Assistant screenshots:', tmp_path)
    rail.click()
    assert abs(editor.bounding_box()['height'] - expanded['height']) <= 2


def test_assistant_unconfigured_preserves_input_and_only_shows_cli_hint(page_sqlite, tmp_path, monkeypatch):
    page = page_sqlite
    stub = _assistant_ready(page, tmp_path, monkeypatch, configured=False)
    page.get_by_test_id('assistant-open').click()
    assert stub.chats == []
    assert 'Model not configured' not in page.get_by_test_id('assistant-panel').inner_text()
    _assistant_send(page, 'Explain the join')
    page.get_by_text(re.compile('Model not configured')).wait_for()
    assert 'qy ai configure' in page.get_by_test_id('assistant-panel').inner_text()
    assert page.get_by_test_id('assistant-input').input_value() == 'Explain the join'
    assert page.get_by_role('button', name='Configure', exact=True).count() == 0
    assert stub.chats == []


def test_assistant_suggested_explanation_requires_tab_then_enter(page_sqlite, tmp_path, monkeypatch):
    page = page_sqlite
    stub = _assistant_ready(page, tmp_path, monkeypatch)
    queries = _assistant_query_requests(page)
    before = page.locator('#sql').input_value()
    page.get_by_test_id('assistant-open').click()
    field = page.get_by_test_id('assistant-input')
    ghost = page.get_by_test_id('assistant-ghost')
    assert field.input_value() == ''
    assert field.get_attribute('placeholder') == ''
    assert ghost.is_visible()
    suggestion = ghost.inner_text()
    assert suggestion == 'Explain this SQL'
    assert ghost.evaluate('el => getComputedStyle(el).pointerEvents') == 'none'
    ghost_alignment = field.evaluate('''el => {
      const ghost = el.parentElement.querySelector('[data-testid="assistant-ghost"]');
      const inputRect = el.getBoundingClientRect(), ghostRect = ghost.getBoundingClientRect();
      const inputStyle = getComputedStyle(el), ghostStyle = getComputedStyle(ghost);
      return {
        textX: inputRect.x + parseFloat(inputStyle.borderLeftWidth) + parseFloat(inputStyle.paddingLeft),
        textY: inputRect.y + parseFloat(inputStyle.borderTopWidth) + parseFloat(inputStyle.paddingTop),
        ghostX: ghostRect.x, ghostY: ghostRect.y,
        matchingFont: inputStyle.fontSize === ghostStyle.fontSize && inputStyle.lineHeight === ghostStyle.lineHeight && inputStyle.fontFamily === ghostStyle.fontFamily
      };
    }''')
    assert abs(ghost_alignment['textX'] - ghost_alignment['ghostX']) <= 1
    assert abs(ghost_alignment['textY'] - ghost_alignment['ghostY']) <= 1
    assert ghost_alignment['matchingFont']
    assert stub.chats == []
    assert stub.requests == []
    field.hover()
    assert page.get_by_test_id('assistant-suggestion-hint').count() == 0
    assert page.get_by_test_id('assistant-panel').locator('kbd').count() == 0
    assert not re.search(r'\b(Tab|Enter)\b', page.get_by_test_id('assistant-panel').inner_text())
    field.focus()
    field.press('Enter')
    assert stub.chats == []
    field.press('Tab')
    assert field.input_value() == suggestion
    assert ghost.count() == 0
    assert field.evaluate('el => document.activeElement === el')
    assert stub.chats == []
    assert stub.requests == []
    field.press('Enter')
    page.get_by_test_id('assistant-messages').get_by_text(stub.response, exact=True).wait_for()
    assert len(stub.chats) == 1 and stub.chats[0]['explain'] is True
    assert stub.chats[0]['sql'] == before
    assert page.get_by_test_id('assistant-apply').count() == 0
    assert page.get_by_test_id('assistant-restore').count() == 0
    page.get_by_test_id('assistant-close').click()
    page.get_by_test_id('assistant-open').click()
    page.wait_for_timeout(200)
    assert len(stub.chats) == 1
    assert page.locator('#sql').input_value() == before
    assert queries == []


@pytest.mark.parametrize('ui_language', ['en', 'zh'])
def test_assistant_has_no_reply_language_settings_on_hover_or_focus(page_sqlite_default_language, tmp_path, monkeypatch, ui_language):
    page = page_sqlite_default_language
    page.evaluate("ui => { localStorage.setItem('qy_lang', ui); localStorage.setItem('qy_assistant_language', 'zh'); }", ui_language)
    stub = _assistant_ready(page, tmp_path, monkeypatch)
    queries = _assistant_query_requests(page)
    original = page.locator('#sql').input_value()
    with page.expect_response('**/api/assistant/preferences') as response:
        page.get_by_test_id('assistant-open').click()
    assert response.value.json()['replyLanguage'] == 'system'
    assert response.value.json()['resolvedReplyLanguage'] == 'en'
    field = page.get_by_test_id('assistant-input')
    before = [page.locator(selector).bounding_box() for selector in
              ('[data-testid="assistant-input"]', '[data-testid="assistant-messages"]', '.toolbar')]
    for action in (field.hover, field.focus):
        action()
        assert page.locator('[data-testid^="assistant-language"], .assistant-language-row').count() == 0
        assert page.get_by_test_id('assistant-ghost').inner_text() == 'Explain this SQL'
        after = [page.locator(selector).bounding_box() for selector in
                 ('[data-testid="assistant-input"]', '[data-testid="assistant-messages"]', '.toolbar')]
        assert before == after
    field.fill('Keep this draft')
    field.hover()
    field.focus()
    assert page.locator('[data-testid^="assistant-language"]').count() == 0
    assert page.locator('#sql').input_value() == original
    assert field.input_value() == 'Keep this draft'
    assert stub.requests == [] and queries == []
    assert all(method == 'GET' for method, _ in stub.preferences_requests)


def test_assistant_cli_reply_language_preserves_drafts_history_and_tab_state(page_sqlite, tmp_path, monkeypatch):
    from conftest import _rust_binary
    page = page_sqlite
    stub = _assistant_ready(page, tmp_path, monkeypatch)
    queries = _assistant_query_requests(page)
    original = page.locator('#sql').input_value()
    page.get_by_test_id('assistant-open').click()
    _assistant_send(page, 'Explain the join without changing the query')
    page.get_by_test_id('assistant-messages').get_by_text(stub.response, exact=True).wait_for()
    field = page.get_by_test_id('assistant-input')
    page.get_by_test_id('assistant-ghost').wait_for()
    history = page.get_by_test_id('assistant-messages').inner_text()
    field.focus()
    field.press('Tab')
    accepted = 'Explain this SQL'
    assert field.input_value() == accepted
    request_count = len(stub.requests)
    subprocess.run([_rust_binary(), '--config', str(stub.config_path), 'ai', 'language', 'zh'], check=True)
    with page.expect_response('**/api/assistant/preferences'):
        page.evaluate("window.dispatchEvent(new Event('focus'))")
    assert field.input_value() == accepted
    assert page.get_by_test_id('assistant-messages').inner_text() == history
    assert len(stub.requests) == request_count
    assert page.locator('#sql').input_value() == original
    page.locator('#tabAdd').click()
    page.get_by_test_id('assistant-open').click()
    assert page.locator('#sql').input_value() == ''
    assert page.get_by_test_id('assistant-ghost').count() == 0
    field.fill('Keep this other tab draft')
    page.locator('#tabs .tab').first.click()
    assert field.input_value() == accepted
    assert page.get_by_test_id('assistant-messages').inner_text() == history
    field.press('Enter')
    page.wait_for_function("() => document.querySelectorAll('.assistant-message-assistant:not([data-testid=assistant-stream])').length === 2")
    assert len(stub.chats) == 2
    assert stub.chats[1]['prompt'] == accepted and stub.chats[1]['explain'] is True
    page.locator('#tabs .tab').nth(1).click()
    assert field.input_value() == 'Keep this other tab draft'
    assert page.locator('#sql').input_value() == ''
    assert page.locator('[data-testid^="assistant-language"]').count() == 0
    assert all(method == 'GET' for method, _ in stub.preferences_requests)
    assert queries == []


def test_assistant_reply_language_rereads_cli_and_system_changes(page_sqlite, tmp_path, monkeypatch):
    """Focus, visibility and reopening fetch fresh server-owned preferences.

    Control that HTTP response rather than changing Python globals invisible
    to a standalone Rust server. Native ConfigManager tests cover the live
    config-file and injectable system-language resolver underneath this DTO.
    """
    page = page_sqlite
    stub = _assistant_ready(page, tmp_path, monkeypatch)
    queries = _assistant_query_requests(page)
    state = {"replyLanguage": "zh", "systemLanguage": "en"}
    reads = []

    def preferences(route):
        stub.preferences_requests.append((route.request.method, {}))
        language = state["replyLanguage"]
        resolved = state["systemLanguage"] if language == "system" else language
        payload = {"replyLanguage": language, "configured": True, "resolvedReplyLanguage": resolved}
        reads.append(payload)
        route.fulfill(json=payload)

    page.route('**/api/assistant/preferences', preferences)
    with page.expect_response('**/api/assistant/preferences'):
        page.get_by_test_id('assistant-open').click()
    ghost = page.get_by_test_id('assistant-ghost')
    page.wait_for_function("document.querySelector('[data-testid=assistant-ghost]')?.textContent === '解读当前 SQL'")
    for language, prompt in [('en', 'Explain this SQL'), ('zh', '解读当前 SQL'), ('system', 'Explain this SQL')]:
        state["replyLanguage"] = language
        before = len(reads)
        with page.expect_response('**/api/assistant/preferences'):
            if language == 'zh':
                page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
            else:
                page.evaluate("window.dispatchEvent(new Event('focus'))")
        page.wait_for_function("prompt => document.querySelector('[data-testid=assistant-ghost]')?.textContent === prompt", arg=prompt)
        assert len(reads) > before and reads[-1]["replyLanguage"] == language
    # The backend's OS language changes independently of the interface locale.
    state["systemLanguage"] = "zh"
    page.get_by_test_id('assistant-close').click()
    with page.expect_response('**/api/assistant/preferences'):
        page.get_by_test_id('assistant-open').click()
    page.wait_for_function("document.querySelector('[data-testid=assistant-ghost]')?.textContent === '解读当前 SQL'")
    assert reads[-1]["replyLanguage"] == "system" and reads[-1]["resolvedReplyLanguage"] == "zh"
    state["replyLanguage"] = "en"
    page.locator('.vg-lang-switch').click()
    page.wait_for_function("document.querySelector('#runLbl')?.textContent === '运行'")
    with page.expect_response('**/api/assistant/preferences'):
        page.get_by_test_id('assistant-open').click()
    page.wait_for_function("document.querySelector('[data-testid=assistant-ghost]')?.textContent === 'Explain this SQL'")
    page.reload(wait_until='networkidle')
    with page.expect_response('**/api/assistant/preferences'):
        page.get_by_test_id('assistant-open').click()
    page.wait_for_function("document.querySelector('[data-testid=assistant-ghost]')?.textContent === 'Explain this SQL'")
    assert ghost.inner_text() == 'Explain this SQL'
    assert page.locator('[data-testid^="assistant-language"]').count() == 0
    assert stub.requests == [] and queries == []
    assert len(reads) >= 7
    assert all(method == 'GET' for method, _ in stub.preferences_requests)


def test_assistant_explanation_suggestion_respects_drafts_empty_sql_and_composition(page_sqlite, tmp_path, monkeypatch):
    page = page_sqlite
    stub = _assistant_ready(page, tmp_path, monkeypatch, sql='')
    page.get_by_test_id('assistant-open').click()
    field = page.get_by_test_id('assistant-input')
    assert field.get_attribute('placeholder') == 'Ask about your SQL…'
    assert page.get_by_test_id('assistant-ghost').count() == 0
    field.focus()
    field.press('Tab')
    assert field.input_value() == ''
    _set_sql(page, 'SELECT id FROM entries LIMIT 10')
    assert field.get_attribute('placeholder') == ''
    assert page.get_by_test_id('assistant-ghost').inner_text() == 'Explain this SQL'
    field.focus()
    field.press('Shift+Tab')
    assert field.input_value() == ''
    field.focus()
    field.evaluate('''el => {
      el.dispatchEvent(new CompositionEvent('compositionstart', {bubbles: true}));
      el.dispatchEvent(new KeyboardEvent('keydown', {key:'Tab', code:'Tab', keyCode:229, isComposing:true, bubbles:true, cancelable:true}));
    }''')
    assert field.input_value() == ''
    field.evaluate("el => el.dispatchEvent(new CompositionEvent('compositionend', {bubbles:true}))")
    field.fill('Keep my draft')
    field.press('Tab')
    assert field.input_value() == 'Keep my draft'
    assert page.get_by_test_id('assistant-ghost').count() == 0
    assert stub.chats == []
    field.fill('')
    field.press('Tab')
    assert field.input_value() == 'Explain this SQL'
    field.fill('Actually, include the note column')
    field.press('Enter')
    page.get_by_test_id('assistant-messages').get_by_text(stub.response, exact=True).wait_for()
    assert len(stub.chats) == 1
    assert stub.chats[0].get('explain') is False
    assert stub.chats[0]['prompt'] == 'Actually, include the note column'


def test_assistant_unsent_draft_and_explanation_intent_survive_hide_and_tab_switch(page_sqlite, tmp_path, monkeypatch):
    page = page_sqlite
    stub = _assistant_ready(page, tmp_path, monkeypatch)
    queries = _assistant_query_requests(page)
    page.get_by_test_id('assistant-open').click()
    field = page.get_by_test_id('assistant-input')
    field.fill('Keep this unsent draft')
    page.get_by_test_id('assistant-close').click()
    page.get_by_test_id('assistant-open').click()
    assert field.input_value() == 'Keep this unsent draft'
    page.locator('#tabAdd').click()
    page.get_by_test_id('assistant-open').click()
    assert field.input_value() == ''
    field.fill('A different tab draft')
    page.locator('#tabs .tab').first.click()
    assert field.input_value() == 'Keep this unsent draft'
    field.fill('')
    field.press('Tab')
    assert field.input_value() == 'Explain this SQL'
    page.get_by_test_id('assistant-close').click()
    page.get_by_test_id('assistant-open').click()
    assert field.input_value() == 'Explain this SQL'
    page.locator('#tabs .tab').nth(1).click()
    assert field.input_value() == 'A different tab draft'
    page.locator('#tabs .tab').first.click()
    assert field.input_value() == 'Explain this SQL'
    assert stub.chats == []
    field.press('Enter')
    page.get_by_test_id('assistant-messages').get_by_text(stub.response, exact=True).wait_for()
    assert len(stub.chats) == 1 and stub.chats[0]['explain'] is True
    assert queries == []


@pytest.mark.parametrize('late_result', ['history', 'error'])
def test_assistant_late_history_load_cannot_replace_a_new_reply(page_sqlite, tmp_path, monkeypatch, late_result):
    page = page_sqlite
    stub = _assistant_ready(page, tmp_path, monkeypatch)
    page.get_by_test_id('assistant-open').click()
    _assistant_explain(page)
    page.get_by_test_id('assistant-messages').get_by_text(stub.response, exact=True).wait_for()
    stale = stub.store.get(stub.chats[0]['conversationId'])
    page.reload(wait_until='networkidle')
    pending = []

    def hold_open_history(route):
        if not pending:
            pending.append(route)
        else:
            stub._route(route)

    page.route('**/api/assistant/conversations?*', hold_open_history)
    page.get_by_test_id('assistant-open').click()
    page.wait_for_timeout(100)
    assert len(pending) == 1
    stub.response = 'The newer explanation must remain visible.'
    _assistant_send(page, 'Explain the selected columns in more detail')
    page.get_by_test_id('assistant-messages').get_by_text(stub.response, exact=True).wait_for()
    if late_result == 'history':
        pending[0].fulfill(json=stale)
    else:
        pending[0].fulfill(status=503, json={'error': 'Old history lookup failed'})
    page.wait_for_timeout(100)
    assert page.get_by_test_id('assistant-messages').get_by_text(stub.response, exact=True).is_visible()
    assert page.locator('.assistant-message').count() == 4
    assert page.get_by_role('alert').count() == 0
    assert len(stub.chats) == 2


def test_assistant_late_history_error_preserves_configuration_error_and_draft(page_sqlite, tmp_path, monkeypatch):
    page = page_sqlite
    stub = _assistant_ready(page, tmp_path, monkeypatch)
    page.get_by_test_id('assistant-open').click()
    _assistant_explain(page)
    page.get_by_test_id('assistant-messages').get_by_text(stub.response, exact=True).wait_for()
    page.reload(wait_until='networkidle')
    stub.configured = False
    pending = []
    page.route('**/api/assistant/conversations?*', lambda route: pending.append(route))
    page.get_by_test_id('assistant-open').click()
    page.wait_for_timeout(100)
    assert len(pending) == 1
    prompt = 'Explain the current SQL again'
    _assistant_send(page, prompt)
    error = page.get_by_role('alert').filter(has_text='qy ai configure')
    error.wait_for()
    before = error.inner_text()
    assert 'Model not configured' in before
    pending[0].fulfill(status=500, json={'error': 'Stale history request failed'})
    page.wait_for_timeout(100)
    assert error.inner_text() == before
    assert page.get_by_test_id('assistant-input').input_value() == prompt
    assert 'Stale history request failed' not in page.get_by_test_id('assistant-panel').inner_text()
    assert len(stub.chats) == 1


def test_assistant_enter_shift_enter_and_ime_composition(page_sqlite, tmp_path, monkeypatch):
    page = page_sqlite
    stub = _assistant_ready(page, tmp_path, monkeypatch, sql='')
    page.get_by_test_id('assistant-open').click()
    field = page.get_by_test_id('assistant-input')
    field.fill('Join entries')
    field.press('Shift+Enter')
    field.press('End')
    field.type('with their owners')
    assert field.input_value() == 'Join entries\nwith their owners'
    field.evaluate("el => el.dispatchEvent(new KeyboardEvent('keydown', {key: 'Enter', code: 'Enter', keyCode: 229, isComposing: true, bubbles: true, cancelable: true}))")
    assert stub.chats == []
    field.press('Enter')
    page.get_by_test_id('assistant-messages').get_by_text(stub.response, exact=True).wait_for()
    assert len(stub.chats) == 1
    assert stub.chats[0]['prompt'] == 'Join entries\nwith their owners'
    assert field.input_value() == ''


def test_assistant_apply_restore_preserves_drafts_and_only_run_executes(page_sqlite, tmp_path, monkeypatch):
    page = page_sqlite
    stub = _assistant_ready(page, tmp_path, monkeypatch, sql='SELECT id FROM entries LIMIT 10')
    queries = _assistant_query_requests(page)
    page.get_by_test_id('assistant-open').click()
    _assistant_explain(page)
    page.get_by_test_id('assistant-messages').get_by_text(stub.response, exact=True).wait_for()
    original = page.locator('#sql').input_value()
    stub.proposal = 'SELECT id, note FROM entries LIMIT 3'
    _assistant_send(page, 'Include note and show only three rows')
    page.wait_for_function('sql => document.querySelector("#sql").value === sql', arg=stub.proposal)
    assert queries == []
    assert page.get_by_test_id('assistant-restore').count() == 1
    assert page.get_by_test_id('assistant-restore').inner_text().strip() == 'Restore previous SQL'
    assert original in page.evaluate("JSON.parse(localStorage.qy_hist).map(h => h.sql)")
    page.get_by_test_id('assistant-restore').click()
    page.wait_for_function('sql => document.querySelector("#sql").value === sql', arg=original)
    assert stub.proposal in page.evaluate("JSON.parse(localStorage.qy_hist).map(h => h.sql)")
    assert 'Include note and show only three rows' in page.get_by_test_id('assistant-messages').inner_text()
    assert queries == []
    page.locator('#runBtn').click()
    page.wait_for_selector('#grid tbody tr')
    assert len(queries) == 1


def test_assistant_restore_repeated_clicks_do_not_create_an_undo_chain(page_sqlite, tmp_path, monkeypatch):
    page = page_sqlite
    original = 'SELECT id FROM entries LIMIT 10'
    stub = _assistant_ready(page, tmp_path, monkeypatch, sql=original)
    page.get_by_test_id('assistant-open').click()
    _assistant_explain(page)
    page.get_by_test_id('assistant-messages').get_by_text(stub.response, exact=True).wait_for()
    stub.proposal = 'SELECT id, note FROM entries LIMIT 3'
    _assistant_send(page, 'Include note and show three rows')
    page.get_by_test_id('assistant-restore').wait_for()
    conversation_id = stub.chats[-1]['conversationId']
    doc = stub.store.get(conversation_id)
    # Pre-fix histories may contain an actionable-looking restore message.
    stub.store.append_message(conversation_id, 'system', 'Previous SQL restored.',
                              checkpointId=doc['checkpoints'][0]['id'])
    page.reload(wait_until='networkidle')
    page.get_by_test_id('assistant-open').click()
    restore = page.get_by_test_id('assistant-restore')
    restore.wait_for()
    assert restore.count() == 1
    assert page.locator('.assistant-message-system').count() == 0
    visible_messages = page.locator('.assistant-message').count()
    queries = _assistant_query_requests(page)
    before = stub.store.get(conversation_id)
    pending = []
    page.route('**/api/assistant/conversations/restore', lambda route: pending.append(route))
    restore.evaluate('el => { el.click(); el.click(); el.click(); }')
    page.wait_for_timeout(100)
    assert len(pending) == 1
    stub._route(pending.pop())
    page.wait_for_function('sql => document.querySelector("#sql").value === sql', arg=original)
    page.get_by_test_id('assistant-restored').wait_for()
    assert restore.count() == 0
    after = stub.store.get(conversation_id)
    assert page.locator('.assistant-message').count() == visible_messages
    assert [cp['id'] for cp in after['checkpoints']] == [cp['id'] for cp in before['checkpoints']]
    assert after['revision'] == before['revision'] + 1
    # A later manual edit can use the original checkpoint again, without
    # manufacturing a checkpoint or chat message for the restoration itself.
    manual = 'SELECT note FROM entries WHERE id = 27'
    _set_sql(page, manual)
    restore.wait_for()
    restore.click()
    page.wait_for_timeout(100)
    assert len(pending) == 1
    stub._route(pending.pop())
    page.wait_for_function('sql => document.querySelector("#sql").value === sql', arg=original)
    assert page.get_by_test_id('assistant-restored').count() == 1
    assert restore.count() == 0
    final = stub.store.get(conversation_id)
    assert page.locator('.assistant-message').count() == visible_messages
    assert [cp['id'] for cp in final['checkpoints']] == [cp['id'] for cp in before['checkpoints']]
    assert queries == []


def test_assistant_panel_stays_above_result_headers_after_resizing(page_sqlite, tmp_path, monkeypatch):
    page = page_sqlite
    page.set_viewport_size({'width': 1280, 'height': 900})
    _assistant_ready(page, tmp_path, monkeypatch, configured=False)
    page.locator('#runBtn').click()
    page.locator('#grid tbody tr').first.wait_for()
    page.get_by_test_id('assistant-open').click()

    def assert_boundaries():
        page.wait_for_function('size => innerWidth === size.width && innerHeight === size.height', arg=page.viewport_size)
        # Let the resize observer settle, then measure the shared row in one
        # browser frame so a window resize cannot split the samples.
        page.evaluate('() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))')
        boxes = page.evaluate('''() => Object.fromEntries(Object.entries({
          panel: '[data-testid="assistant-panel"]', toolbar: '.toolbar',
          header: '#grid thead th', composer: '[data-testid="assistant-input"]'
        }).map(([name, selector]) => [name, document.querySelector(selector).getBoundingClientRect().toJSON()]))''')
        panel, toolbar, header, composer = (boxes[key] for key in ('panel', 'toolbar', 'header', 'composer'))
        bottom = panel['y'] + panel['height']
        assert abs(bottom - toolbar['y'] - toolbar['height']) <= 2
        assert bottom <= header['y'] + 1
        assert composer['y'] >= panel['y'], {'panel': panel, 'composer': composer}
        assert composer['y'] + composer['height'] <= bottom, {'panel': panel, 'composer': composer}
        assert panel['x'] + panel['width'] <= page.viewport_size['width']
        assert page.get_by_test_id('assistant-messages').evaluate('el => el.getBoundingClientRect().bottom <= el.parentElement.getBoundingClientRect().bottom')

    assert_boundaries()
    _drag(page, '#edresizer', 0, 80)
    assert_boundaries()
    page.set_viewport_size({'width': 1000, 'height': 700})
    assert_boundaries()
    _drag(page, '#edresizer', 0, -120)
    assert_boundaries()
    field = page.get_by_test_id('assistant-input')
    box = field.bounding_box()
    page.mouse.move(box['x'] + box['width'] - 3, box['y'] + box['height'] - 3)
    page.mouse.down()
    page.mouse.move(box['x'] + box['width'] - 3, box['y'] + box['height'] + 100, steps=5)
    page.mouse.up()
    assert field.bounding_box()['height'] == 140
    assert_boundaries()
    _drag(page, '#edresizer', 0, -600)
    assert page.locator('.editor-input').bounding_box()['height'] == 200
    assert_boundaries()
    page.set_viewport_size({'width': 1280, 'height': 900})
    assert_boundaries()
    page.get_by_test_id('assistant-close').click()
    toolbar = page.locator('.toolbar').bounding_box()
    editor = page.get_by_test_id('editor-workspace').bounding_box()
    assert abs(toolbar['width'] - editor['width']) <= 2
    assert toolbar['y'] + toolbar['height'] <= page.locator('#grid thead th').first.bounding_box()['y']


@pytest.mark.parametrize('has_results', [True, False])
def test_assistant_editor_can_expand_to_status_bar_and_restore_results(page_sqlite, tmp_path, monkeypatch, has_results):
    page = page_sqlite
    page.set_viewport_size({'width': 1920, 'height': 1200})
    _assistant_ready(page, tmp_path, monkeypatch, configured=False)
    original = page.locator('#sql').input_value()
    if has_results:
        page.locator('#runBtn').click()
        page.locator('#grid tbody tr').first.wait_for()
        page.locator('#status').wait_for()
    else:
        assert page.locator('#status').is_hidden()
    queries = _assistant_query_requests(page)
    page.get_by_test_id('assistant-open').click()

    def assert_bottom_controls_fit(*, near_status=False):
        page.wait_for_function('''() => {
          const panel = document.querySelector('[data-testid="assistant-panel"]').getBoundingClientRect();
          const status = document.querySelector('#status');
          const limit = status.offsetHeight ? status.getBoundingClientRect().top : document.querySelector('.vg-section').getBoundingClientRect().bottom;
          return panel.bottom <= limit + 1 && limit <= window.innerHeight;
        }''')
        limit = page.evaluate('''() => { const status = document.querySelector('#status');
          return status.offsetHeight ? status.getBoundingClientRect().top : document.querySelector('.vg-section').getBoundingClientRect().bottom;
        }''')
        workspace = page.get_by_test_id('editor-workspace').bounding_box()
        panel = page.get_by_test_id('assistant-panel').bounding_box()
        toolbar = page.locator('.toolbar').bounding_box()
        composer = page.get_by_test_id('assistant-input').bounding_box()
        bottom = workspace['y'] + workspace['height']
        assert bottom <= limit + 1
        assert abs(panel['y'] + panel['height'] - bottom) <= 1
        assert abs(toolbar['y'] + toolbar['height'] - bottom) <= 1
        assert composer['y'] >= panel['y']
        assert composer['y'] + composer['height'] <= bottom
        assert limit <= page.viewport_size['height']
        if near_status:
            assert limit - bottom <= 12, {'workspace': workspace, 'limit': limit}
        for selector in ('#runBtn', '#fmtBtn', '#expBtn', '#csvBtn', '#jsonBtn', '#maxRows', '#histBtn', '#linkBtn'):
            control = page.locator(selector).bounding_box()
            assert control['y'] >= toolbar['y']
            assert control['y'] + control['height'] <= bottom
        assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth')

    _drag(page, '#edresizer', 0, 2000)
    assert_bottom_controls_fit(near_status=True)
    assert page.locator('.editor-input').bounding_box()['height'] > 1200 * 0.7
    saved_height = page.evaluate('localStorage.qy_edh')
    expanded_toolbar_height = page.locator('.toolbar').bounding_box()['height']
    page.screenshot(path=str(tmp_path / 'assistant-full-height.png'))

    # A smaller viewport and wrapped toolbar must re-clamp the same saved
    # height to the actual room, rather than hiding the footer or chat input.
    page.set_viewport_size({'width': 1000, 'height': 700})
    assert_bottom_controls_fit(near_status=True)
    assert page.locator('.toolbar').bounding_box()['height'] > expanded_toolbar_height
    assert page.evaluate('localStorage.qy_edh') == saved_height
    page.screenshot(path=str(tmp_path / 'assistant-full-height-narrow.png'))

    # Hiding and reopening in a smaller window must retain the user's larger
    # preferred height, so returning to the original window restores it.
    page.get_by_test_id('assistant-close').click()
    assert page.locator('.editor-input').bounding_box()['height'] == 118
    page.get_by_test_id('assistant-open').click()
    assert_bottom_controls_fit(near_status=True)
    assert page.evaluate('localStorage.qy_edh') == saved_height
    page.set_viewport_size({'width': 1920, 'height': 1200})
    page.wait_for_function('height => Math.abs(document.querySelector(".editor-input").getBoundingClientRect().height - Number(height)) <= 1', arg=saved_height)
    assert_bottom_controls_fit(near_status=True)
    page.set_viewport_size({'width': 1000, 'height': 700})
    assert_bottom_controls_fit(near_status=True)

    _drag(page, '#edresizer', 0, -400)
    assert_bottom_controls_fit()
    grid = page.locator('#grid').bounding_box()
    assert grid['height'] > 100
    if has_results:
        header = page.locator('#grid thead th').first.bounding_box()
        assert header['y'] >= page.get_by_test_id('assistant-panel').bounding_box()['y'] + page.get_by_test_id('assistant-panel').bounding_box()['height']
        assert header['y'] + header['height'] <= page.locator('#status').bounding_box()['y']
    _drag(page, '#edresizer', 0, 2000)
    assert_bottom_controls_fit(near_status=True)
    small_grid_height = page.locator('#grid').bounding_box()['height']
    page.get_by_test_id('assistant-close').click()
    assert page.locator('.editor-input').bounding_box()['height'] == 118
    assert page.locator('#grid').bounding_box()['height'] > small_grid_height + 150
    if has_results:
        assert page.locator('#grid thead th').first.bounding_box()['y'] + header['height'] <= page.locator('#status').bounding_box()['y']
    assert page.locator('#sql').input_value() == original
    assert queries == []


def test_assistant_inflight_manual_edit_requires_explicit_application(page_sqlite, tmp_path, monkeypatch):
    page = page_sqlite
    stub = _assistant_ready(page, tmp_path, monkeypatch, sql='')
    page.get_by_test_id('assistant-open').click()
    stub.proposal = 'SELECT id FROM entries LIMIT 3'
    stub.hold = True
    _assistant_send(page, 'Write a short query')
    stub.wait_pending()
    manual = 'SELECT note FROM entries WHERE id = 77'
    _set_sql(page, manual)
    stub.complete()
    page.get_by_test_id('assistant-apply').wait_for()
    assert page.locator('#sql').input_value() == manual
    assert page.get_by_test_id('assistant-restore').count() == 0
    page.get_by_test_id('assistant-apply').click()
    page.wait_for_function('sql => document.querySelector("#sql").value === sql', arg=stub.proposal)
    assert manual in page.evaluate("JSON.parse(localStorage.qy_hist).map(h => h.sql)")
    page.get_by_test_id('assistant-restore').click()
    page.wait_for_function('sql => document.querySelector("#sql").value === sql', arg=manual)


@pytest.mark.parametrize('navigation', ['tab', 'close', 'environment'])
def test_assistant_late_reply_cannot_overwrite_other_context(page_sqlite, tmp_path, monkeypatch, navigation):
    page = page_sqlite
    stub = _assistant_ready(page, tmp_path, monkeypatch, sql='')
    page.get_by_test_id('assistant-open').click()
    stub.proposal = 'SELECT id FROM entries LIMIT 7'
    stub.hold = True
    _assistant_send(page, 'Write seven rows')
    stub.wait_pending()
    if navigation == 'tab':
        page.locator('#tabAdd').click()
        _set_sql(page, 'SELECT 55 AS other_tab')
    elif navigation == 'close':
        page.locator('.tab.on .x').click()
        page.locator('#queryEmptyState').wait_for()
    else:
        page.locator('#esw .ep[data-env="local"]').click()
        _set_sql(page, 'SELECT 66 AS other_environment')
    current = page.locator('#sql').input_value() if navigation != 'close' else None
    stub.complete()
    page.wait_for_timeout(250)
    if navigation == 'close':
        assert page.locator('#sql').count() == 0
        assert page.locator('#tabs .tab').count() == 0
    else:
        assert page.locator('#sql').input_value() == current
        if navigation == 'environment':
            assert page.locator('#esw .ep.on').get_attribute('data-env') == 'local'


def test_assistant_conversation_reopens_closed_tab_with_checkpoints(page_sqlite, tmp_path, monkeypatch):
    page = page_sqlite
    stub = _assistant_ready(page, tmp_path, monkeypatch, sql='')
    queries = _assistant_query_requests(page)
    page.get_by_test_id('assistant-open').click()
    stub.proposal = 'SELECT id FROM entries LIMIT 4'
    _assistant_send(page, 'Find four entries')
    page.wait_for_function('sql => document.querySelector("#sql").value === sql', arg=stub.proposal)
    page.get_by_test_id('assistant-restore').wait_for()
    page.locator('.tab.on .x').click()
    page.locator('#queryEmptyState').wait_for()
    page.reload(wait_until='networkidle')
    page.locator('#histBtn').click()
    page.get_by_test_id('history-conversations').click()
    page.get_by_test_id('conversation-item').filter(has_text='Find four entries').click()
    page.get_by_test_id('assistant-panel').wait_for()
    assert page.locator('#sql').input_value() == stub.proposal
    assert 'Find four entries' in page.get_by_test_id('assistant-messages').inner_text()
    assert page.get_by_test_id('assistant-restore').count() == 1
    assert queries == []
    count = page.locator('#tabs .tab').count()
    page.locator('#histBtn').click()
    page.get_by_test_id('history-conversations').click()
    page.get_by_test_id('conversation-item').filter(has_text='Find four entries').click()
    assert page.locator('#tabs .tab').count() == count
    assert len(stub.chats) == 1


@pytest.mark.parametrize('failure', ['provider', 'interrupted'])
def test_assistant_failed_reply_cannot_apply_partial_sql(page_sqlite, tmp_path, monkeypatch, failure):
    page = page_sqlite
    stub = _assistant_ready(page, tmp_path, monkeypatch, sql='')
    queries = _assistant_query_requests(page)
    page.get_by_test_id('assistant-open').click()
    stub.response = 'Here is a draft: SELECT id FROM'
    stub.proposal = 'SELECT id FROM entries LIMIT 2'
    if failure == 'provider':
        stub.error = 'Model temporarily unavailable. Try again.'
    else:
        stub.close_without_done = True
    _assistant_send(page, 'Write a query')
    page.get_by_text(re.compile('temporarily unavailable|interrupted')).wait_for()
    assert page.locator('#sql').input_value() == ''
    assert page.get_by_test_id('assistant-restore').count() == 0
    assert page.get_by_test_id('assistant-apply').count() == 0
    assert queries == []


def test_assistant_stream_scroll_keeps_composer_fixed_and_respects_reader(page_sqlite, tmp_path, monkeypatch):
    page = page_sqlite
    stub = _assistant_ready(page, tmp_path, monkeypatch, sql='')
    page.get_by_test_id('assistant-open').click()
    # A controllable browser ReadableStream exercises incremental rendering,
    # unlike route.fulfill(), which delivers its body all at once.
    page.evaluate('''() => {
      const original = window.fetch.bind(window);
      window.fetch = async (url, init) => {
        if (String(url).endsWith('/api/assistant/chat')) {
          window.__assistantRequest = JSON.parse(init.body);
          const stream = new ReadableStream({start(controller) { window.__assistantController = controller; }});
          return new Response(stream, {headers: {'Content-Type': 'application/x-ndjson'}});
        }
        return original(url, init);
      };
      window.__assistantChunk = events => window.__assistantController.enqueue(
        new TextEncoder().encode(events.map(event => JSON.stringify(event)).join('\\n') + '\\n'));
    }''')
    _assistant_send(page, 'Explain this step by step')
    page.wait_for_function('Boolean(window.__assistantRequest && window.__assistantController)')
    request = page.evaluate('window.__assistantRequest')
    ident = {key: request[key] for key in ('requestId', 'conversationId')}
    messages = page.get_by_test_id('assistant-messages')
    composer_before = page.get_by_test_id('assistant-input').bounding_box()
    first = '\n\n'.join(f'Step {i}: Read the relevant table and verify the join keys before choosing the query.' for i in range(40))
    page.evaluate('events => window.__assistantChunk(events)', [dict(ident, type='request'), dict(ident, type='text_delta', delta=first)])
    page.wait_for_function('''() => { const el = document.querySelector('[data-testid="assistant-messages"]');
      return el.scrollHeight > el.clientHeight && el.scrollHeight - el.scrollTop - el.clientHeight < 10; }''')
    scrollbar = _assistant_scrollbar_styles(page)
    assert scrollbar['trackTop'] == '38px'
    assert scrollbar['width'] == '4px'
    assert messages.evaluate('''(el, marginTop) => {
      const scrollport = el.getBoundingClientRect();
      const handle = document.querySelector('[data-testid="assistant-close"]').getBoundingClientRect();
      const divider = document.querySelector('[data-testid="assistant-divider"]').getBoundingClientRect();
      const trackTop = scrollport.top + parseFloat(marginTop);
      const hit = document.elementFromPoint(scrollport.right - 2, trackTop + 2);
      return Math.abs(scrollport.right - divider.left) <= 1 && trackTop >= handle.bottom
        && !hit?.closest('[data-testid="assistant-close"]')
        && getComputedStyle(el, '::-webkit-scrollbar').width === '4px';
    }''', scrollbar['trackTop'])
    assert page.locator('#sql').input_value() == ''
    messages.evaluate('el => { el.scrollTop = 0; el.dispatchEvent(new Event("scroll")); }')
    tail = '\n\nThe relationship is now clear.'
    page.evaluate('events => window.__assistantChunk(events)', [dict(ident, type='text_delta', delta=tail)])
    page.wait_for_function('''() => document.querySelector('[data-testid="assistant-messages"]').textContent.includes('The relationship is now clear.')''')
    assert messages.evaluate('el => el.scrollTop') < 5
    assert abs(page.get_by_test_id('assistant-input').bounding_box()['y'] - composer_before['y']) <= 2
    assert page.evaluate('window.scrollY') == 0
    stub.response = first + tail
    done = stub.events(request)[-1]
    page.evaluate('event => { window.__assistantChunk([event]); window.__assistantController.close(); }', done)


def test_assistant_divider_restores_width_after_collapse(page_sqlite, tmp_path, monkeypatch):
    page = page_sqlite
    _assistant_ready(page, tmp_path, monkeypatch, configured=False)
    page.get_by_test_id('assistant-open').click()
    panel = page.get_by_test_id('assistant-panel')
    before = panel.bounding_box()['width']
    divider = page.get_by_test_id('assistant-divider').bounding_box()
    page.mouse.move(divider['x'] + divider['width'] / 2, divider['y'] + divider['height'] / 2)
    page.mouse.down()
    page.mouse.move(divider['x'] + 80, divider['y'] + divider['height'] / 2, steps=8)
    page.mouse.up()
    resized = panel.bounding_box()['width']
    assert resized > before + 40
    close = page.get_by_test_id('assistant-close')
    assert close.evaluate('el => el.parentElement === document.querySelector("[data-testid=assistant-divider]").parentElement')
    close_box = close.bounding_box()
    x, y = close_box['x'] + close_box['width'] / 2, close_box['y'] + close_box['height'] / 2
    page.mouse.move(x, y)
    page.mouse.down()
    page.mouse.move(x + 6, y, steps=3)
    page.mouse.up()
    page.get_by_test_id('assistant-open').click()
    assert abs(panel.bounding_box()['width'] - resized) <= 2
    page.get_by_test_id('assistant-divider').focus()
    page.get_by_test_id('assistant-divider').press('ArrowRight')
    assert panel.bounding_box()['width'] > resized
    page.get_by_test_id('assistant-divider').press('ArrowLeft')
    assert abs(panel.bounding_box()['width'] - resized) <= 2
    page.get_by_test_id('assistant-divider').press('Tab')
    assert close.evaluate('el => document.activeElement === el')
    close.press('Enter')
    page.get_by_test_id('assistant-open').click()
    assert abs(panel.bounding_box()['width'] - resized) <= 2


def test_assistant_saved_query_edit_creates_draft_preserves_template(page_sqlite, tmp_path, monkeypatch):
    page = page_sqlite
    stub = _AssistantBrowserStub(page, tmp_path, monkeypatch)
    template = 'SELECT id, note FROM entries LIMIT 10'
    page.route('**/api/queries', lambda route: route.fulfill(json=[{
        'name': 'entries-template', 'queryId': 'assistant-template', 'db': 'notes',
        'desc': 'Recent entries template', 'sql': template, 'params': []}]))
    page.reload(wait_until='networkidle')
    _select_sqlite(page)
    page.locator('.query-index-children [data-q="entries-template"]').click()
    assert page.locator('#sql').get_attribute('readonly') is not None
    page.get_by_test_id('assistant-open').click()
    _assistant_explain(page)
    page.get_by_test_id('assistant-messages').get_by_text(stub.response, exact=True).wait_for()
    queries = _assistant_query_requests(page)
    stub.proposal = 'SELECT id, note FROM entries WHERE id > 20 LIMIT 5'
    _assistant_send(page, 'Filter to id greater than twenty and limit to five')
    page.wait_for_function('sql => document.querySelector("#sql").value === sql', arg=stub.proposal)
    assert page.locator('#sql').get_attribute('readonly') is None
    tabs = page.evaluate('JSON.parse(localStorage.qy_tabs)')
    assert next(tab for tab in tabs if tab.get('savedQueryId') == 'assistant-template')['sql'] == template
    assert any(tab['sql'] == stub.proposal and not tab.get('savedQueryId') for tab in tabs)
    assert queries == []


def test_assistant_close_flushes_latest_manual_sql_to_history(page_sqlite, tmp_path, monkeypatch):
    page = page_sqlite
    stub = _assistant_ready(page, tmp_path, monkeypatch)
    page.get_by_test_id('assistant-open').click()
    _assistant_explain(page)
    page.get_by_test_id('assistant-messages').get_by_text(stub.response, exact=True).wait_for()
    latest = 'SELECT note FROM entries WHERE id = 221'
    _set_sql(page, latest)
    page.locator('.tab.on .x').click()
    page.locator('#queryEmptyState').wait_for()
    page.locator('#histBtn').click()
    page.get_by_test_id('history-conversations').click()
    page.get_by_test_id('conversation-item').first.click()
    page.wait_for_function('sql => document.querySelector("#sql")?.value === sql', arg=latest)
    assert len(stub.chats) == 1


def test_assistant_manual_edit_during_apply_roundtrip_remains_restorable(page_sqlite, tmp_path, monkeypatch):
    page = page_sqlite
    stub = _assistant_ready(page, tmp_path, monkeypatch, sql='')
    page.get_by_test_id('assistant-open').click()
    pending = []
    page.route('**/api/assistant/conversations/apply', lambda route: pending.append(route))
    stub.proposal = 'SELECT id FROM entries LIMIT 8'
    _assistant_send(page, 'Show eight entries')
    page.wait_for_timeout(100)
    assert len(pending) == 1
    manual = 'SELECT note FROM entries WHERE id = 99'
    _set_sql(page, manual)
    stub._route(pending.pop())
    page.get_by_test_id('assistant-apply').wait_for()
    assert page.locator('#sql').input_value() == manual
    assert page.get_by_test_id('assistant-restore').count() == 0
    page.unroute('**/api/assistant/conversations/apply')
    page.get_by_test_id('assistant-apply').click()
    page.wait_for_function('sql => document.querySelector("#sql").value === sql', arg=stub.proposal)
    page.get_by_test_id('assistant-restore').click()
    page.wait_for_function('sql => document.querySelector("#sql").value === sql', arg=manual)


def test_assistant_history_search_empty_and_unavailable_connection(page_sqlite, tmp_path, monkeypatch):
    page = page_sqlite
    stub = _assistant_ready(page, tmp_path, monkeypatch, configured=False)
    queries = _assistant_query_requests(page)
    page.locator('#histBtn').click()
    page.get_by_test_id('history-conversations').click()
    page.get_by_text('No conversations yet.', exact=True).wait_for()
    page.keyboard.press('Escape')
    for title in ('Daily orders report', 'Session analysis'):
        stub.store.create(db='unavailable', env='dev', workspace='removed-workspace',
                          sql='SELECT 1', fingerprint='removed', title=title)
    page.locator('#histBtn').click()
    page.get_by_test_id('history-conversations').click()
    page.get_by_test_id('conversation-item').first.wait_for()
    assert page.get_by_test_id('conversation-item').count() == 2
    search = page.locator('.modal .hsearch')
    search.fill('orders')
    assert page.get_by_test_id('conversation-item').count() == 1
    assert 'Daily orders report' in page.get_by_test_id('conversation-item').inner_text()
    search.fill('does-not-exist')
    assert page.get_by_test_id('conversation-item').count() == 0
    page.get_by_text('No matching conversations.', exact=True).wait_for()
    search.fill('orders')
    original = page.locator('#sql').input_value()
    page.get_by_test_id('conversation-item').click()
    page.get_by_text("This conversation's connection is no longer available.", exact=True).wait_for()
    assert page.locator('#sql').input_value() == original
    assert queries == []
    page.get_by_test_id('history-queries').click()
    assert search.input_value() == ''


def test_assistant_existing_conversation_loads_when_model_is_unconfigured(page_sqlite, tmp_path, monkeypatch):
    page = page_sqlite
    stub = _assistant_ready(page, tmp_path, monkeypatch)
    page.get_by_test_id('assistant-open').click()
    _assistant_explain(page)
    page.get_by_test_id('assistant-messages').get_by_text(stub.response, exact=True).wait_for()
    stub.configured = False
    page.reload(wait_until='networkidle')
    page.get_by_test_id('assistant-open').click()
    page.get_by_test_id('assistant-messages').get_by_text(stub.response, exact=True).wait_for()
    assert len(stub.chats) == 1
    _assistant_send(page, 'Explain another detail')
    page.get_by_text(re.compile('Model not configured')).wait_for()
    assert page.get_by_test_id('assistant-input').input_value() == 'Explain another detail'
    assert stub.response in page.get_by_test_id('assistant-messages').inner_text()


def test_assistant_close_during_conversation_creation_keeps_latest_sql(page_sqlite, tmp_path, monkeypatch):
    page = page_sqlite
    stub = _assistant_ready(page, tmp_path, monkeypatch, sql='')
    page.get_by_test_id('assistant-open').click()
    pending = []
    page.route('**/api/assistant/conversations', lambda route: pending.append(route)
               if route.request.method == 'POST' else stub._route(route))
    _assistant_send(page, 'Help write a query')
    page.wait_for_timeout(100)
    assert len(pending) == 1
    latest = 'SELECT id FROM entries WHERE id = 159'
    _set_sql(page, latest)
    page.locator('.tab.on .x').click()
    page.locator('#queryEmptyState').wait_for()
    stub._route(pending.pop())
    page.locator('#histBtn').click()
    page.get_by_test_id('history-conversations').click()
    page.get_by_test_id('conversation-item').first.click()
    page.wait_for_function('sql => document.querySelector("#sql")?.value === sql', arg=latest)
    assert stub.chats == []


@pytest.mark.parametrize('action', ['apply', 'restore'])
def test_assistant_edit_cancels_pending_environment_autorun(page_sqlite, tmp_path, monkeypatch, action):
    page = page_sqlite
    original = 'SELECT id FROM entries LIMIT 10'
    stub = _assistant_ready(page, tmp_path, monkeypatch, sql=original)
    if action == 'restore':
        page.get_by_test_id('assistant-open').click()
        _assistant_explain(page)
        page.get_by_test_id('assistant-messages').get_by_text(stub.response, exact=True).wait_for()
        stub.proposal = 'SELECT id FROM entries LIMIT 2'
        _assistant_send(page, 'Show two entries')
        page.wait_for_function('sql => document.querySelector("#sql").value === sql', arg=stub.proposal)
        page.locator('#esw .ep[data-env="local"]').click()
        page.wait_for_selector('#grid tbody tr')
        # Reload clears the frontend metadata cache while preserving dev's
        # conversation. Navigating back must wait for its new table request.
        page.reload(wait_until='networkidle')
    requests = _assistant_query_requests(page)
    pending = []
    page.route('**/api/tables?*', lambda route: pending.append(route))
    destination = 'dev' if action == 'restore' else 'local'
    page.locator(f'#esw .ep[data-env="{destination}"]').click()
    page.wait_for_timeout(100)
    assert pending
    page.get_by_test_id('assistant-open').click()
    if action == 'restore':
        page.get_by_test_id('assistant-restore').click()
        expected = original
    else:
        _assistant_explain(page)
        page.get_by_test_id('assistant-messages').get_by_text(stub.response, exact=True).wait_for()
        stub.proposal = 'SELECT id, note FROM entries LIMIT 3'
        _assistant_send(page, 'Include the note and show three')
        expected = stub.proposal
    page.wait_for_function('sql => document.querySelector("#sql").value === sql', arg=expected)
    for route in pending:
        route.fulfill(json={'engine': 'sqlite', 'tables': ['entries'], 'capped': False})
    page.locator('#tbl-panel [data-t="entries"]').wait_for()
    page.wait_for_timeout(150)
    assert requests == []
    assert page.locator('#sql').input_value() == expected


def test_fresh_default_language_is_chinese_and_switch_persists(page_sqlite_default_language, tmp_path, monkeypatch):
    page = page_sqlite_default_language
    _AssistantBrowserStub(page, tmp_path, monkeypatch, configured=False)
    page.evaluate("localStorage.removeItem('qy_lang')")
    page.reload(wait_until='networkidle')
    assert page.locator('#runLbl').inner_text() == '运行'
    assert page.locator('.vg-lang-switch').inner_text() == '中'
    _select_sqlite(page)
    assert re.search(r'[\u4e00-\u9fff]', page.get_by_test_id('assistant-open').inner_text())
    page.locator('.vg-lang-switch').click()
    page.wait_for_function("document.querySelector('#runLbl')?.textContent === 'Run'")
    assert page.evaluate("localStorage.getItem('qy_lang')") == 'en'
    assert page.get_by_test_id('assistant-open').inner_text() == 'SQL Assistant'
    page.reload(wait_until='networkidle')
    assert page.locator('#runLbl').inner_text() == 'Run'
    page.locator('.vg-lang-switch').click()
    page.wait_for_function("document.querySelector('#runLbl')?.textContent === '运行'")
    assert page.evaluate("localStorage.getItem('qy_lang')") == 'zh'
    page.reload(wait_until='networkidle')
    assert page.locator('#runLbl').inner_text() == '运行'


@pytest.mark.parametrize('language', ['zh', 'en'])
def test_assistant_localizes_explanation_checkpoint_configuration_and_history(page_sqlite_default_language, tmp_path, monkeypatch, language):
    page = page_sqlite_default_language
    page.evaluate('(language) => localStorage.setItem("qy_lang", language)', language)
    stub = _assistant_ready(page, tmp_path, monkeypatch)
    # Reply language is a backend DTO, independent of the Python test process
    # and of the standalone server's config path chosen at startup.
    page.route('**/api/assistant/preferences', lambda route: route.fulfill(json={
        'replyLanguage': language, 'configured': True, 'resolvedReplyLanguage': language}))
    if language == 'zh':
        stub.response = '这条查询从 entries 表读取 id 和 note，最多返回 10 行。'
    with page.expect_response('**/api/assistant/preferences'):
        page.get_by_test_id('assistant-open').click()
    field = page.get_by_test_id('assistant-input')
    suggestion = '解读当前 SQL' if language == 'zh' else 'Explain this SQL'
    page.wait_for_function("expected => document.querySelector('[data-testid=assistant-ghost]')?.textContent === expected", arg=suggestion)
    assert field.get_attribute('placeholder') == ''
    assert page.get_by_test_id('assistant-ghost').inner_text() == suggestion
    assert page.get_by_test_id('assistant-suggestion-hint').count() == 0
    assert stub.chats == []
    _assistant_explain(page)
    page.get_by_test_id('assistant-messages').get_by_text(stub.response, exact=True).wait_for()
    assert stub.chats[0]['prompt'] == suggestion
    field = page.get_by_test_id('assistant-input')
    if language == 'zh':
        assert re.search(r'[\u4e00-\u9fff]', page.get_by_test_id('assistant-ghost').inner_text())
        assert re.search(r'[\u4e00-\u9fff]', page.get_by_test_id('assistant-close').get_attribute('title'))
    else:
        assert page.get_by_test_id('assistant-ghost').inner_text() == suggestion
    stub.proposal = 'SELECT note FROM entries LIMIT 2'
    if language == 'zh':
        stub.response = '### **查询已更新**\n\n只读取 `note`，最多返回 **2 行**。\n\n```sql\nSELECT note FROM entries LIMIT 2;\n```'
    _assistant_send(page, '只显示两行' if language == 'zh' else 'Show two rows')
    page.wait_for_function('sql => document.querySelector("#sql").value === sql', arg=stub.proposal)
    restore_text = page.get_by_test_id('assistant-restore').inner_text()
    assert ('恢复' in restore_text) if language == 'zh' else restore_text.strip() == 'Restore previous SQL'
    field.hover()
    assert page.get_by_test_id('assistant-ghost').inner_text() == suggestion
    for mode in ('dark', 'light'):
        if page.evaluate('document.documentElement.dataset.mode') != mode:
            page.locator('.vg-switcher-mode').click()
        page.mouse.move(500, 30)
        page.screenshot(path=str(tmp_path / f'assistant-language-{language}-{mode}.png'))
        page.get_by_test_id('assistant-close').click()
        rail = page.get_by_test_id('assistant-open')
        label = rail.locator('span')
        assert label.inner_text() == ('SQL 助手' if language == 'zh' else 'SQL Assistant')
        assert label.evaluate('el => getComputedStyle(el).writingMode') == 'vertical-rl'
        page.screenshot(path=str(tmp_path / f'assistant-collapsed-{language}-{mode}.png'))
        page.get_by_test_id('assistant-open').click()
    stub.configured = False
    prompt = '继续解读' if language == 'zh' else 'Explain another detail'
    _assistant_send(page, prompt)
    page.get_by_role('alert').filter(has_text='qy ai configure').wait_for()
    assert field.input_value() == prompt
    error = page.get_by_role('alert').filter(has_text='qy ai configure').inner_text()
    assert ('Model not configured' not in error and re.search(r'[\u4e00-\u9fff]', error)) if language == 'zh' else 'Model not configured' in error
    page.locator('#histBtn').click()
    for testid in ('history-queries', 'history-conversations'):
        text = page.get_by_test_id(testid).inner_text()
        assert bool(re.search(r'[\u4e00-\u9fff]', text)) == (language == 'zh')
    page.get_by_test_id('history-conversations').click()
    page.get_by_test_id('conversation-item').first.wait_for()


@pytest.mark.parametrize('history_arrives', ['during_generation', 'after_generation'])
def test_assistant_history_reopen_preserves_live_session(page_sqlite, tmp_path, monkeypatch, history_arrives):
    page = page_sqlite

    def wait_for_route(pending):
        deadline = time.monotonic() + 5
        while not pending and time.monotonic() < deadline:
            page.wait_for_timeout(10)
        assert len(pending) == 1

    stub = _assistant_ready(page, tmp_path, monkeypatch)
    page.get_by_test_id('assistant-open').click()
    _assistant_explain(page)
    page.get_by_test_id('assistant-messages').get_by_text(stub.response, exact=True).wait_for()
    queries = _assistant_query_requests(page)
    stub.hold = True
    stub.response = 'The newer reply keeps the note and limits the query to four rows.'
    stub.proposal = 'SELECT id, note FROM entries LIMIT 4'
    _assistant_send(page, 'Show four rows')
    page.wait_for_function('document.querySelector("[data-testid=assistant-stream]") !== null')
    wait_for_route(stub.pending)
    history_reads = []

    def hold_history(route):
        conversation_id = parse_qs(urlparse(route.request.url).query)['id'][0]
        history_reads.append((route, stub.store.get(conversation_id)))

    page.route('**/api/assistant/conversations?id=*', hold_history)
    page.locator('#histBtn').click()
    page.get_by_test_id('history-conversations').click()
    page.get_by_test_id('conversation-item').first.click()
    wait_for_route(history_reads)

    if history_arrives == 'after_generation':
        stub.complete()
        page.wait_for_function('sql => document.querySelector("#sql").value === sql', arg=stub.proposal)
    route, stale_conversation = history_reads.pop()
    route.fulfill(json=stale_conversation)
    page.get_by_test_id('history-conversations').wait_for(state='hidden')

    if history_arrives == 'during_generation':
        assert page.get_by_test_id('assistant-stream').is_visible()
        # Reopening must not unlock Enter while the original request is active.
        _assistant_send(page, 'Keep this unsent draft')
        assert page.get_by_test_id('assistant-input').input_value() == 'Keep this unsent draft'
        assert len(stub.chats) == 2
        stub.complete()
        page.wait_for_function('sql => document.querySelector("#sql").value === sql', arg=stub.proposal)
    page.get_by_test_id('assistant-messages').get_by_text(stub.response, exact=True).wait_for()
    assert page.get_by_test_id('assistant-restore').count() == 1
    assert page.get_by_test_id('assistant-stream').count() == 0
    assert len(stub.chats) == 2
    assert queries == []


@pytest.mark.parametrize('manual_edit', [False, True])
def test_assistant_apply_lost_response_retry_preserves_drafts_and_checkpoints(page_sqlite, tmp_path, monkeypatch, manual_edit):
    page = page_sqlite
    original = 'SELECT id FROM entries LIMIT 10'
    # A standalone host freezes this explicit path at process startup. Point
    # the deterministic model/store boundary at that same isolated history so
    # it sees conversations created by the real native HTTP handler.
    startup_history = os.environ['QUARRY_AI_HOME']
    assert os.path.commonpath([startup_history, str(tmp_path)]) == str(tmp_path)
    stub = _assistant_ready(page, tmp_path, monkeypatch, sql=original)
    monkeypatch.setenv('QUARRY_AI_HOME', startup_history)
    # Use the real server connection fingerprint so Apply crosses the real
    # HTTP handler and store; only the model reply remains deterministic.
    page.route('**/api/assistant/conversations', lambda route: route.continue_()
               if route.request.method == 'POST' else stub._route(route))
    page.route('**/api/assistant/conversations/update', lambda route: route.continue_())
    attempts, committed = [], []

    def lose_first_response(route):
        attempts.append(route.request.post_data_json)
        response = route.fetch()
        assert response.status == 200
        if len(attempts) == 1:
            committed.append(response.json())
            route.abort('failed')
        else:
            route.fulfill(response=response)

    page.route('**/api/assistant/conversations/apply', lose_first_response)
    queries = _assistant_query_requests(page)
    stub.proposal = 'SELECT id, note FROM entries LIMIT 4'
    page.get_by_test_id('assistant-open').click()
    _assistant_send(page, 'Include note and show four rows')
    page.get_by_role('alert').wait_for()
    assert len(attempts) == 1 and len(committed[0]['checkpoints']) == 1
    assert committed[0]['sql'] == stub.proposal
    assert page.locator('#sql').input_value() == original
    manual = 'SELECT note FROM entries WHERE id = 23'
    if manual_edit:
        with page.expect_response(lambda response: response.url.endswith('/api/assistant/conversations/update') and response.status == 409):
            _set_sql(page, manual)
        page.get_by_role('alert').filter(has_text='This conversation changed.').wait_for()
        assert page.locator('#sql').input_value() == manual
        assert page.get_by_test_id('assistant-apply').is_visible()
        assert page.get_by_test_id('assistant-restore').count() == 0
    page.get_by_test_id('assistant-apply').click()
    page.wait_for_function('sql => document.querySelector("#sql").value === sql', arg=stub.proposal)
    page.get_by_test_id('assistant-restore').wait_for()
    final = stub.store.get(committed[0]['id'])
    assert len(attempts) == 2
    if manual_edit:
        assert attempts[1]['revision'] > attempts[0]['revision']
        assert len(final['checkpoints']) == 2
        assert final['checkpoints'][-1]['beforeSql'] == manual
        page.get_by_test_id('assistant-restore').click()
        page.wait_for_function('sql => document.querySelector("#sql").value === sql', arg=manual)
    else:
        assert attempts[0]['revision'] == attempts[1]['revision']
        assert final['revision'] == committed[0]['revision']
        assert final['checkpoints'] == committed[0]['checkpoints']
        assert final['checkpoints'][0]['beforeSql'] == original
    assert page.get_by_role('alert').count() == 0
    assert queries == []



def _route_workspace_proxy_state(page, *, enabled, discovered):
    def respond(route):
        response = route.fetch()
        payload = response.json()
        for item in payload["items"]:
            item["proxyEnabled"] = enabled
        payload["proxyDiscovered"] = {"host": "127.0.0.1", "port": 6152, "source": "system"} if discovered else None
        route.fulfill(response=response, json=payload)
    page.route("**/api/workspaces**", respond)


def _route_keepalive_state(page, state, calls=None):
    def respond(route):
        path = urlparse(route.request.url).path
        method = route.request.method
        if calls is not None:
            calls.append((method, path))
        if method == "POST" and path.endswith("/up"):
            state["running"] = True
        elif method == "POST" and path.endswith("/down"):
            state["running"] = False
        tunnels = ([{"connection": "shop", "env": "dev", "state": "reconnecting"}]
                   if state.get("mode") == "reconnecting" else [])
        route.fulfill(json={"workspace": "/tmp/ws", "enabled": True, "reconnect": True,
                            "keeper": {"running": state["running"], "pid": 4242 if state["running"] else None},
                            "tunnels": tunnels, "updatedAt": time.time()})
    page.route("**/api/keepalive**", respond)


@contextmanager
def _restartable_gui_process(tmp_path):
    import signal
    import urllib.request
    from conftest import _rust_binary, _write_ws

    _write_ws(tmp_path)
    config = tmp_path / "upgrade-config.toml"
    config.write_text("", encoding="utf-8")
    with socket.socket() as address:
        address.bind(("127.0.0.1", 0))
        port = address.getsockname()[1]
    binary = _rust_binary()
    command = [binary, "--config", str(config), "--workspace", str(tmp_path), "gui", "--port", str(port), "--no-browser"]
    env = dict(os.environ, QUARRY_CONFIG=str(config), QUARRY_UPDATE_CHECK="0")
    log_path = tmp_path / "upgrade-server.log"
    log = log_path.open("ab")

    class Server:
        base = f"http://127.0.0.1:{port}"
        process = None

        def start(self):
            assert self.process is None
            self.process = subprocess.Popen(command, env=env, stdout=log, stderr=log)
            for _ in range(100):
                if self.process.poll() is not None:
                    raise AssertionError("GUI exited: " + log_path.read_text())
                try:
                    with urllib.request.urlopen(self.base + "/api/version", timeout=1) as response:
                        if response.status == 200:
                            return
                except OSError:
                    time.sleep(0.05)
            raise AssertionError("GUI startup timed out")

        def stop(self):
            process, self.process = self.process, None
            if process is None:
                return
            if process.poll() is None:
                process.send_signal(signal.SIGINT)
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
                    raise AssertionError("GUI did not stop with its live SSE connection")

    server = Server()
    try:
        server.start()
        yield server
    finally:
        server.stop()
        log.close()


@contextmanager
def _isolated_indicator_page(browser, tmp_path, monkeypatch):
    monkeypatch.setenv("QUARRY_CONFIG", str(tmp_path / "config.toml"))
    (tmp_path / "config.toml").write_text("", encoding="utf-8")
    with _running_gui(tmp_path) as base:
        ctx, page = _mk_page(browser, base)
        try:
            yield page
            errors = [error for error in page._console_errors
                      if "Failed to load resource" not in error and "net::ERR_" not in error]
            assert not errors
        finally:
            page.unroute_all(behavior="wait")
            ctx.close()


# Hosted UI contract tests use the built bundle with the platform marker.
# Network fixtures exercise browser behavior; Rust platform tests cover IAM and ACLs.
def _hosted_workbench(page, *, online=True, engine="sqlite", launch_fragment="", expect_login=False, cloud_local=False, cloud_resources=None):
    state = {'online': online, 'queries': [], 'local_requests': [],
             'assistant_requests': [], 'operations': [], 'refreshes': 0,
             'cloud_local': cloud_local, 'cloud_requests': [], 'cloud_resources': list(cloud_resources or [])}
    remote = dict(id='remote-notes', project='lab', db='notes', env='prod',
                  engine=engine, production=True)
    page.add_init_script("""(() => {
      // Route-backed platform fixtures do not cover worker fetches. The genuine
      // offline-shell test below runs a real service worker against static HTML.
      if ('serviceWorker' in navigator) navigator.serviceWorker.register = async () => { throw new Error('service worker disabled for intercepted API fixture'); };
      if (!localStorage.getItem('ylab.console.session.v1')) localStorage.setItem('ylab.console.session.v1', JSON.stringify({access_token:'alpha-token',refresh_token:'alpha-refresh',expires_in:3600,user:{id:'alpha'}}));
    })()""")

    def document(route):
        if route.request.resource_type != 'document':
            route.continue_()
            return
        response = route.fetch()
        route.fulfill(response=response, body=response.text().replace(
            '<head>', '<head><meta name="quarry-mode" content="platform">', 1))
    page.route('**/quarry/**', document)

    def api(route):
        request = route.request
        parsed = urlparse(request.url)
        path = parsed.path.replace('/api/db/', '/api/', 1)
        body = request.post_data_json if request.method == 'POST' else {}
        account = request.headers.get('authorization', '').replace('Bearer ', '').split('-')[0]
        if state['cloud_local'] and (path.startswith('/api/local/') or path == '/api/schema/import'):
            state['cloud_requests'].append((path, body))
            if path == '/api/local/up' and body.get('sourceResourceId'):
                state['cloud_resources'] = [dict(id='cloud:abc', project='lab', db='notes', env='local',
                                                 placement='cloud', engine=engine, production=False,
                                                 image=body.get('image') or 'postgres:16-alpine',
                                                 sourceResourceId=body['sourceResourceId'])]
                value = {'created': True, 'resources': state['cloud_resources']}
            elif path == '/api/local/ticket':
                value = {'ticket': 'qt_fixture', 'resourceId': body['resourceId'], 'engine': engine,
                         'database': 'workspace_ab_notes', 'user': 'quarry', 'password': 'quarry'}
            elif path == '/api/local/down' and body.get('purge'):
                state['cloud_resources'] = []
                value = {'purged': True}
            else:
                value = {'ok': True}
            route.fulfill(json=value)
            return
        if path in ('/api/pair', '/api/unpair', '/api/personal') or path.startswith('/api/local/'):
            state['local_requests'].append(request.url)
            route.abort()
            return
        if not state['online']:
            route.fulfill(status=503, json={'error': {'message': 'remote unavailable'}})
            return
        if path == '/api/iam/auth/refresh':
            if state.get('refresh_error'):
                route.fulfill(status=503, json={'error': {'code': 'unavailable', 'message': 'Cloud authentication unavailable'}})
                return
            state['refreshes'] += 1
            value = {'access_token': 'alpha-rotated', 'refresh_token': 'alpha-next-refresh', 'expires_in': 3600, 'user': {'id': 'alpha'}}
        elif path in state.get('cloud_failures', {}):
            status = state['cloud_failures'][path]
            route.fulfill(status=status, json={'error': {'code': 'forbidden' if status == 403 else 'unavailable', 'message': 'Cloud operation unavailable'}})
            return
        elif state.get('expired_live_iam') and path == '/api/assistant/chat' and request.headers.get('authorization') == 'Bearer alpha-token':
            route.fulfill(status=401, json={'error': 'IAM token expired'})
            return
        elif path == '/api/platform':
            value = {'mode': 'hosted', 'principal': {'id': account},
                     'capabilities': {'assistant': True, 'cloudLocal': state['cloud_local']},
                     'resources': [remote] + state['cloud_resources']}
        elif path == '/api/tables':
            value = {'engine': 'sqlite', 'tables': ['entries'], 'capped': False}
        elif path == '/api/columns':
            value = {'columns': ['id'], 'types': {'id': 'INTEGER'}}
        elif path == '/api/health':
            value = {'ok': True}
        elif path == '/api/query':
            state['queries'].append(body)
            if state.get('hold_query'):
                state['held_query'] = route
                return
            value = {'columns': [{'name': 'value', 'type': 'INTEGER'}], 'rows': [{'value': 11}],
                     'rowCount': 1, 'truncated': False, 'elapsedMs': 1, 'engine': 'sqlite', 'sql': body['sql'],
                     'downloadBytes': 12, 'sizeIsEstimated': True}
            if state.get('large_result'):
                value['rows'] = [{'value': 'x' * 600000}]
                value['downloadBytes'] = 600000
        elif path == '/api/assistant/config':
            value = {'configured': True, 'model': 'fixture'}
        elif path == '/api/assistant/chat':
            state['assistant_requests'].append(body)
            conversation = body['conversation']
            conversation['messages'] += [
                {'id': 'question', 'role': 'user', 'content': body['prompt']},
                {'id': 'answer', 'role': 'assistant', 'content': 'Generated SQL', 'sql': 'select 99 as generated',
                 'status': 'complete', 'baseRevision': conversation['revision']}]
            events = [dict(type='sql_proposal', sql='select 99 as generated', messageId='answer'),
                      dict(type='done', conversation=conversation)]
            stream = '\n'.join(json.dumps(dict(event, requestId=body['requestId'], conversationId=conversation['id'])) for event in events) + '\n'
            if state.get('hold_assistant'):
                state['held_assistant'] = (route, stream)
                return
            route.fulfill(content_type='application/x-ndjson', body=stream)
            return
        elif path == '/api/cancel':
            state['operations'].append((path, body))
            value = {'ok': True}
        else:
            route.fulfill(status=404, json={'error': f'unsupported fixture route {path}'})
            return
        route.fulfill(json=value)
    page.route('**/api/db/**', api)
    page.route('**/api/iam/auth/refresh', api)
    def unexpected_loopback(route):
        state['local_requests'].append(route.request.url)
        route.abort()
    page.route('http://127.0.0.1:18766/**', unexpected_loopback)
    origin = urlparse(page.url)
    # Changing the query forces a new document, as in a CLI-opened browser tab;
    # changing only the fragment would keep the fixture's standalone document.
    launch_path = '?cli-launch=1' + launch_fragment if launch_fragment else ''
    page.goto(f'{origin.scheme}://{origin.netloc}/quarry/{launch_path}', wait_until='networkidle')
    if expect_login:
        page.get_by_role('heading', name='Sign in to Quarry', exact=True).wait_for()
    else:
        page.locator('[data-testid="platform-status"]').wait_for(state='attached')
    return state


def _open_platform_status(page):
    details = page.locator('.platform-connection')
    if details.get_attribute('open') is None:
        details.locator('summary').click()


def _stub_hosted_update(page, *, current='2.0.0', latest=None):
    state = {'current': current, 'latest': latest, 'unavailable': False, 'requests': []}

    def update(route):
        state['requests'].append(route.request.headers)
        if state['unavailable']:
            route.fulfill(status=503)
            return
        current, latest = state['current'], state['latest']
        response = {'current': current, 'latest': latest, 'available': bool(latest and latest > current)}
        if latest:
            response['releaseNotesUrl'] = f'https://github.com/yiminspace/quarry/releases/tag/v{latest}'
        route.fulfill(json=response)

    page.route('**/api/hosted/update', update)
    return state


def test_hosted_update_notice_tracks_available_and_dismissed_releases(page_sqlite):
    from playwright.sync_api import expect

    page = page_sqlite
    state = _stub_hosted_update(page, latest='2.0.0')
    page.reload(wait_until='networkidle')
    assert not state['requests']  # Standalone workbench does not check hosted releases.
    page.clock.install()
    workbench = _hosted_workbench(page)
    notice = page.get_by_test_id('hosted-update')
    expect(notice).to_have_count(0)
    assert state['requests']
    assert all('authorization' not in headers and 'cookie' not in headers for headers in state['requests'])

    def refocus():
        with page.expect_response('**/api/hosted/update') as check:
            page.evaluate("window.dispatchEvent(new Event('focus'))")
        check.value.finished()

    page.locator('#sql').fill('select 17 as update_draft')
    state['latest'] = '2.0.1'
    with page.expect_response('**/api/hosted/update'):
        page.clock.fast_forward(30 * 60 * 1000)
    expect(notice).to_contain_text('Quarry v2.0.1 is now available')
    expect(notice.get_by_role('link', name='View release notes')).to_have_attribute(
        'href', 'https://github.com/yiminspace/quarry/releases/tag/v2.0.1')
    notice.get_by_role('button', name='Dismiss update notice').click()
    expect(notice).to_have_count(0)
    expect(page.locator('#sql')).to_have_value('select 17 as update_draft')
    page.reload(wait_until='networkidle')
    expect(notice).to_have_count(0)

    state['latest'] = '2.0.2'
    refocus()
    expect(notice).to_contain_text('Quarry v2.0.2 is now available')
    page.locator('.vg-lang-switch').click()
    expect(notice).to_contain_text('Quarry v2.0.2 已发布')
    expect(notice.get_by_role('link', name='查看发布说明')).to_be_visible()
    state['current'] = '2.0.2'
    refocus()
    expect(notice).to_have_count(0)
    expect(page.locator('#sql')).to_have_value('select 17 as update_draft')
    assert not workbench['queries']


def test_hosted_update_check_failure_leaves_workbench_usable(page_sqlite):
    from playwright.sync_api import expect

    page = page_sqlite
    state = _stub_hosted_update(page)
    state['unavailable'] = True
    _hosted_workbench(page)
    assert state['requests']
    expect(page.get_by_test_id('hosted-update')).to_have_count(0)
    page.locator('#sql').fill('select 22 as update_unavailable')
    expect(page.locator('#sql')).to_have_value('select 22 as update_unavailable')


def _browser_records(page):
    return page.evaluate('''() => {
      const key = 'qy_platform:' + JSON.stringify([location.origin, 'alpha']) + ':recovery';
      return JSON.parse(localStorage.getItem(key))?.values || {};
    }''')


def test_platform_disconnected_editor_keeps_account_scoped_draft_without_queries(page_sqlite):
    page = page_sqlite
    state = _hosted_workbench(page, online=False)
    page.locator('#sql').fill('select 42 as offline_draft')
    assert page.locator('[data-testid="remote-status"]').text_content() == 'Remote: Disconnected'
    assert page.locator('[data-testid="personal-storage-status"]').text_content() == 'History and drafts stay in this browser'
    page.reload(wait_until='networkidle')
    assert page.locator('#sql').input_value() == 'select 42 as offline_draft'
    assert not state['queries']
    assert not page.locator('#ciBtn').is_visible()
    assert not page.locator('#wsBtn').is_visible()
    assert not page.locator('#kaBadge').is_visible()
    page.evaluate("""() => { const value = JSON.parse(localStorage.getItem('ylab.console.session.v1')); value.user.id = 'beta'; value.access_token = 'beta-token'; value.refresh_token = 'beta-refresh'; localStorage.setItem('ylab.console.session.v1', JSON.stringify(value)); }""")
    page.reload(wait_until='networkidle')
    assert page.locator('#sql').input_value() == ''
    assert not state['queries']


def test_platform_cloud_query_history_stays_in_browser(page_sqlite):
    page = page_sqlite
    state = _hosted_workbench(page)
    page.locator('.dbrow[data-db="lab/notes"]').click()
    page.locator('#sql').fill('select 11 as remote_value')
    page.locator('#runBtn').click()
    page.wait_for_function("document.querySelector('#grid').textContent.includes('11')")
    page.reload(wait_until='networkidle')
    page.locator('#histBtn').click()
    assert page.locator('#hlist').get_by_text('select 11 as remote_value', exact=True).is_visible()
    page.keyboard.press('Escape')
    assert page.locator('#sql').input_value() == 'select 11 as remote_value'
    assert state['queries'][0]['resourceId'] == 'remote-notes'
    assert 'qy_tabres' not in _browser_records(page)
    assert len(state['queries']) == 1
    assert not state['local_requests']

    # Clearing browser records does not fetch any durable history from the server.
    page.evaluate("Object.keys(localStorage).filter(key => key.startsWith('qy_platform:')).forEach(key => localStorage.removeItem(key))")
    page.reload(wait_until='networkidle')
    page.locator('#histBtn').click()
    assert page.locator('#hlist').get_by_text('select 11 as remote_value', exact=True).count() == 0
    assert not state['local_requests']
    assert len(state['queries']) == 1


def test_platform_cloud_local_create_connect_and_delete_without_running_sql(page_sqlite):
    page = page_sqlite
    page.on('dialog', lambda dialog: dialog.accept())
    state = _hosted_workbench(page, engine='postgres', cloud_local=True)
    page.locator('.dbrow[data-db="lab/notes"]').click()
    page.locator('#sql').fill('select 1 as keep_this_draft')
    page.locator('#ciBtn').click()
    panel = page.get_by_test_id('cloud-local-panel')
    panel.wait_for()
    page.get_by_test_id('cloud-local-image').fill('postgres:15-alpine')
    page.get_by_test_id('cloud-local-create').click()
    page.wait_for_function("!document.querySelector('#cibox')")
    assert ('/api/local/up', {'sourceResourceId': 'remote-notes', 'engine': 'postgres', 'image': 'postgres:15-alpine'}) in state['cloud_requests']

    # The new cloud Local is a separate, labelled environment of the same database.
    page.locator('.dbrow[data-db="lab/notes"]').click()
    page.get_by_text('Cloud Local', exact=True).first.click()
    page.locator('#ciBtn').click()
    page.get_by_test_id('cloud-local-connect').click()
    command = page.get_by_test_id('cloud-local-command')
    command.wait_for()
    assert command.text_content().startswith('qy local connect ')
    assert command.text_content().endswith('--port 5433 --ticket qt_fixture')
    assert page.get_by_test_id('cloud-local-url').text_content() == 'postgresql://quarry:quarry@127.0.0.1:5433/workspace_ab_notes'
    page.get_by_test_id('cloud-local-delete').click()
    page.wait_for_function("!document.querySelector('#cibox')")
    assert ('/api/local/down', {'resourceId': 'cloud:abc', 'purge': True}) in state['cloud_requests']
    assert page.locator('#sql').input_value() == 'select 1 as keep_this_draft'
    assert not state['queries']
    assert not state['local_requests']


def test_platform_cloud_local_sync_start_stop_send_exact_targets_and_keep_draft(page_sqlite):
    page = page_sqlite
    answers = []
    page.on('dialog', lambda dialog: dialog.accept() if answers.pop(0) else dialog.dismiss())
    local = dict(id='cloud:abc', project='lab', db='notes', env='local', placement='cloud', engine='postgres',
                 production=False, image='postgres:16-alpine', sourceResourceId='remote-notes')
    state = _hosted_workbench(page, engine='postgres', cloud_local=True, cloud_resources=[local])
    page.locator('.dbrow[data-db="lab/notes"]').click()
    page.get_by_text('Cloud Local', exact=True).first.click()
    page.locator('#sql').fill('select 2 as keep_this_draft')
    page.locator('#ciBtn').click()
    page.get_by_test_id('cloud-local-panel').wait_for()

    # Cancelling the destructive schema sync sends nothing.
    answers.append(False)
    page.get_by_test_id('cloud-local-sync').click()
    page.wait_for_timeout(300)
    assert not any(path == '/api/schema/import' for path, _ in state['cloud_requests'])
    answers.append(True)
    page.get_by_test_id('cloud-local-sync').click()
    page.wait_for_function("!document.querySelector('[data-testid=cloud-local-sync]').disabled")
    page.get_by_test_id('cloud-local-start').click()
    page.wait_for_function("!document.querySelector('[data-testid=cloud-local-start]').disabled")
    page.get_by_test_id('cloud-local-stop').click()
    page.wait_for_function("!document.querySelector('[data-testid=cloud-local-stop]').disabled")
    assert state['cloud_requests'] == [
        ('/api/schema/import', {'resourceId': 'cloud:abc', 'sourceResourceId': 'remote-notes'}),
        ('/api/local/up', {'resourceId': 'cloud:abc'}),
        ('/api/local/down', {'resourceId': 'cloud:abc'}),
    ]
    assert not answers
    page.keyboard.press('Escape')
    assert page.locator('#sql').input_value() == 'select 2 as keep_this_draft'
    assert not state['queries']
    assert not state['local_requests']


def test_platform_without_cloud_local_capability_shows_no_local_administration(page_sqlite):
    page = page_sqlite
    state = _hosted_workbench(page, engine='postgres')
    page.locator('.dbrow[data-db="lab/notes"]').click()
    page.locator('#sql').wait_for()
    assert page.locator('#ciBtn').is_hidden()
    assert page.get_by_test_id('cloud-local-panel').count() == 0
    assert page.locator('#ciUp').count() == 0
    assert not state['local_requests'] and not state['cloud_requests']


def test_platform_background_reconnect_preserves_draft_without_query_replay(page_sqlite):
    page = page_sqlite
    state = _hosted_workbench(page, online=False)
    page.locator('#sql').fill('select 55 as keep_during_cloud_disconnect')
    assert page.get_by_test_id('remote-status').text_content() == 'Remote: Disconnected'
    state['online'] = True
    # No click or reload: the periodic retry refreshes the authorized directory.
    page.wait_for_function("document.querySelector('[data-testid=remote-status]').textContent === 'Remote: Connected'", timeout=15000)
    assert page.locator('#sql').input_value() == 'select 55 as keep_during_cloud_disconnect'
    assert not state['queries']
    assert not state['local_requests']
    assert 'keep_during_cloud_disconnect' in json.dumps(_browser_records(page))


def test_platform_assistant_conversation_proposal_restore_stays_in_browser(page_sqlite):
    page = page_sqlite
    state = _hosted_workbench(page)
    page.locator('.dbrow[data-db="lab/notes"]').click()
    page.locator('#sql').fill('select 7 as original')
    page.get_by_role('button', name='Open SQL assistant', exact=True).click()
    page.get_by_test_id('assistant-input').fill('Generate a query')
    page.get_by_test_id('assistant-input').press('Enter')
    page.wait_for_function("document.querySelector('#sql').value === 'select 99 as generated'")
    assert not state['queries']
    page.get_by_test_id('assistant-restore').click()
    page.wait_for_function("document.querySelector('#sql').value === 'select 7 as original'")
    conversations = json.loads(_browser_records(page)['qy_assistant_conversations'])
    assert next(iter(conversations.values()))['sql'] == 'select 7 as original'
    assert len(next(iter(conversations.values()))['checkpoints']) == 1
    assert state['assistant_requests'][0]['resourceId'] == 'remote-notes'
    page.reload(wait_until='networkidle')
    assert page.locator('#sql').input_value() == 'select 7 as original'
    page.get_by_role('button', name='Open SQL assistant', exact=True).click()
    assert 'Generated SQL' in page.get_by_test_id('assistant-messages').inner_text()
    assert not state['queries']


def test_platform_browser_storage_failure_preserves_and_exports_draft(page_sqlite, tmp_path):
    page = page_sqlite
    state = _hosted_workbench(page)
    page.evaluate('''() => {
      const write = Storage.prototype.setItem;
      Storage.prototype.setItem = function (key, value) {
        if (key.startsWith('qy_platform:')) throw new DOMException('Full', 'QuotaExceededError');
        return write.call(this, key, value);
      };
    }''')
    page.locator('#sql').fill('select 2 as unsaved_browser_draft')
    _open_platform_status(page)
    page.get_by_text('Browser storage is unavailable. Keep this page open or export recovery.').wait_for()
    assert page.locator('#sql').input_value() == 'select 2 as unsaved_browser_draft'
    with page.expect_download() as download:
        page.get_by_role('button', name='Export personal recovery', exact=True).click()
    target = tmp_path / 'recovery.json'
    download.value.save_as(target)
    recovery = json.loads(target.read_text())
    assert any(tab['sql'] == 'select 2 as unsaved_browser_draft' for tab in json.loads(recovery['values']['qy_tabs']))
    assert not state['queries']
    assert not state['local_requests']




def test_platform_cancel_query_never_repaints_grid_from_late_response(page_sqlite):
    page = page_sqlite
    state = _hosted_workbench(page)
    state['hold_query'] = True
    page.locator('.dbrow[data-db="lab/notes"]').click()
    page.locator('#sql').fill('select 1 as slow_result')
    page.locator('#runBtn').click()
    page.get_by_test_id('cancel-platform-query').wait_for()
    page.get_by_test_id('cancel-platform-query').click()
    page.get_by_test_id('cancel-platform-query').wait_for(state='hidden')
    assert state['operations'][-1][0] == '/api/cancel'
    assert state['operations'][-1][1]['requestId'] == state['queries'][0]['requestId']
    state['held_query'].fulfill(json={'columns': [{'name': 'late', 'type': 'INTEGER'}], 'rows': [{'late': 999}],
        'rowCount': 1, 'truncated': False, 'elapsedMs': 1, 'engine': 'sqlite', 'sql': 'select 1 as slow_result',
        'downloadBytes': 12, 'sizeIsEstimated': True})
    page.wait_for_load_state('networkidle')
    assert not page.locator('#status').is_visible()
    assert page.locator('#sql').input_value() == 'select 1 as slow_result'


def test_platform_late_cancel_ack_preserves_new_query_pending_and_result(page_sqlite):
    page = page_sqlite
    _hosted_workbench(page)
    queries, cancellations = [], []
    page.route('**/api/db/query', lambda route: queries.append(route))
    page.route('**/api/db/cancel', lambda route: cancellations.append(route))

    def wait_for_requests(requests, count):
        deadline = time.monotonic() + 5
        while len(requests) < count and time.monotonic() < deadline:
            page.wait_for_timeout(10)
        assert len(requests) == count

    def respond(route, value):
        route.fulfill(json={'columns': [{'name': 'value', 'type': 'INTEGER'}], 'rows': [{'value': value}],
            'rowCount': 1, 'truncated': False, 'elapsedMs': 1, 'engine': 'sqlite',
            'sql': route.request.post_data_json['sql'], 'downloadBytes': 12, 'sizeIsEstimated': True})

    page.locator('.dbrow[data-db="lab/notes"]').click()
    page.locator('#sql').fill('select 1 as old_pending_query')
    page.locator('#runBtn').click()
    wait_for_requests(queries, 1)
    page.get_by_test_id('cancel-platform-query').click()
    wait_for_requests(cancellations, 1)
    assert cancellations[0].request.post_data_json['requestId'] == queries[0].request.post_data_json['requestId']

    # The replacement request starts on the same tab before cancellation of the
    # old request is acknowledged. Its spinner and result belong to the new ID.
    page.locator('#sql').fill('select 2 as newer_pending_query')
    page.locator('#runBtn').click()
    wait_for_requests(queries, 2)
    assert queries[0].request.post_data_json['requestId'] != queries[1].request.post_data_json['requestId']
    with page.expect_response('**/api/db/cancel') as acknowledged:
        cancellations[0].fulfill(json={'cancelled': True})
    acknowledged.value.finished()
    page.locator('#sql').click()
    assert page.get_by_test_id('cancel-platform-query').is_visible()

    respond(queries[1], 202)
    page.wait_for_function("document.querySelector('#grid')?.textContent.includes('202')", timeout=5000)
    page.get_by_test_id('cancel-platform-query').wait_for(state='hidden')
    respond(queries[0], 999)
    page.wait_for_load_state('networkidle')
    assert '202' in page.locator('#grid').inner_text()
    assert '999' not in page.locator('#grid').inner_text()
    assert page.locator('#sql').input_value() == 'select 2 as newer_pending_query'


def test_platform_cached_shell_reopens_with_entire_network_offline(page_sqlite, tmp_path):
    from functools import partial
    from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
    from pathlib import Path
    import threading

    assets = Path(__file__).resolve().parents[1] / 'web/dist'
    hosted = tmp_path / 'offline-site' / 'quarry'
    shutil.copytree(assets, hosted)
    index = hosted / 'index.html'
    index.write_text(index.read_text().replace('<head>', '<head><meta name="quarry-mode" content="platform">', 1))
    handler = partial(SimpleHTTPRequestHandler, directory=str(hosted.parent))
    server = ThreadingHTTPServer(('127.0.0.1', 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    page = page_sqlite
    page.add_init_script("""localStorage.setItem('ylab.console.session.v1', JSON.stringify({access_token:'offline-token',refresh_token:'offline-refresh',expires_in:3600,user:{id:'offline-user'}}));""")
    try:
        page.goto(f'http://127.0.0.1:{server.server_port}/quarry/', wait_until='networkidle')
        page.locator('#sql').fill('select 314 as offline_shell_draft')
        page.wait_for_function(r"""async () => {
          const names = await caches.keys();
          const name = names.find(value => value.startsWith('quarry-platform-shell-'));
          if (!name || !navigator.serviceWorker.controller) return false;
          const cache = await caches.open(name); const urls = (await cache.keys()).map(request => request.url);
          return !!await cache.match('/quarry/') && urls.some(url => /\/App-[^/]+\.js$/.test(url)) && urls.some(url => /\.woff2$/.test(url));
        }""")
        assert page.evaluate("""async () => { const names = await caches.keys(); for (const name of names.filter(name => name.startsWith('quarry-platform-shell-'))) { const urls = (await (await caches.open(name)).keys()).map(request => request.url); if (urls.some(url => new URL(url).pathname.startsWith('/api/'))) return false; } return true; }""")
        page.context.set_offline(True)
        page.reload(wait_until='domcontentloaded')
        page.locator('#sql').wait_for(state='visible')
        assert page.locator('#sql').input_value() == 'select 314 as offline_shell_draft'
        page.locator('#sql').fill('select 271 as edited_fully_offline')
        page.reload(wait_until='domcontentloaded')
        page.locator('#sql').wait_for(state='visible')
        assert page.locator('#sql').input_value() == 'select 271 as edited_fully_offline'
        assert 'Disconnected' in page.get_by_test_id('remote-status').text_content()
        assert page.get_by_test_id('personal-storage-status').text_content() == 'History and drafts stay in this browser'
    finally:
        page.context.set_offline(False)
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.mark.parametrize('upgrade_existing_worker', [False, True])
def test_platform_offline_icon_font_keeps_version_query_and_rejects_other_queries(page_sqlite, tmp_path, upgrade_existing_worker):
    import base64
    from functools import partial
    import hashlib
    from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
    from pathlib import Path
    import threading
    from urllib.parse import urljoin

    assets = Path(__file__).resolve().parents[1] / 'web/dist'
    hosted = tmp_path / 'offline-font-site' / 'quarry'
    shutil.copytree(assets, hosted)
    index = hosted / 'index.html'
    index.write_text(index.read_text().replace('<head>', '<head><meta name="quarry-mode" content="platform">', 1))
    bootstrap = re.search(r'<script>(.*?)</script>', index.read_text(), re.S).group(1)
    bootstrap_hash = base64.b64encode(hashlib.sha256(bootstrap.encode()).digest()).decode()
    (hosted / 'upgrade.html').write_text('<!doctype html><title>Previous editor worker</title>')
    (hosted / 'legacy-worker.js').write_text("self.addEventListener('install',event=>event.waitUntil(self.skipWaiting()));self.addEventListener('activate',event=>event.waitUntil(self.clients.claim()));")

    class Handler(SimpleHTTPRequestHandler):
        def do_GET(self):
            if upgrade_existing_worker and self.path == '/quarry/' and self.headers.get('Sec-Fetch-Dest') == 'empty':
                # Keep the previous worker active while the new worker installs.
                # Its warm messages do not know the new font cache policy.
                time.sleep(0.2)
            super().do_GET()

        def end_headers(self):
            # The test must exercise CacheStorage, never an HTTP/font disk-cache hit.
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Content-Security-Policy', f"default-src 'self'; script-src 'self' 'sha256-{bootstrap_hash}'; style-src 'self' 'unsafe-inline'; font-src 'self'; connect-src 'self'")
            super().end_headers()

    server = ThreadingHTTPServer(('127.0.0.1', 0), partial(Handler, directory=str(hosted.parent)))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    page = page_sqlite
    page.add_init_script("localStorage.setItem('ylab.console.session.v1', JSON.stringify({access_token:'font-test',refresh_token:'font-refresh',expires_in:3600,user:{id:'font-user'}}));")
    cdp = page.context.new_cdp_session(page)
    cdp.send('Network.enable')
    cdp.send('Network.setCacheDisabled', {'cacheDisabled': True})
    font_responses = []
    page.on('response', lambda response: font_responses.append((response.status, response.from_service_worker))
            if '/tabler-icons-' in response.url and '.woff2?' in response.url else None)
    try:
        origin = f'http://127.0.0.1:{server.server_port}'
        if upgrade_existing_worker:
            page.goto(origin + '/quarry/upgrade.html')
            page.evaluate("async () => { await navigator.serviceWorker.register('/quarry/legacy-worker.js', {scope:'/quarry/'}); await navigator.serviceWorker.ready; }")
            page.wait_for_function("() => navigator.serviceWorker.controller?.scriptURL.endsWith('/legacy-worker.js')")
        page.goto(origin + '/quarry/', wait_until='networkidle')
        page.locator('#sql').wait_for()
        page.wait_for_function(r"""async () => {
          const font = performance.getEntriesByType('resource').find(entry => /\/tabler-icons-[^/]+\.woff2\?v\d+\.\d+\.\d+$/.test(entry.name));
          if (!font || !navigator.serviceWorker.controller || !document.fonts.check('12px tabler-icons')) return false;
          for (const name of await caches.keys()) {
            if (name.startsWith('quarry-platform-shell-') && await (await caches.open(name)).match(font.name)) return true;
          }
          return false;
        }""")
        font = page.evaluate("() => performance.getEntriesByType('resource').find(entry => entry.name.includes('/tabler-icons-') && entry.name.includes('.woff2?')).name")
        module = urljoin(page.url, page.locator('script[type="module"][src]').get_attribute('src'))
        private_requests = [font + '&token=cache-guard', module + '?token=cache-guard']
        for url in private_requests:
            assert page.evaluate('url => fetch(url).then(response => response.status)', url) == 200
        cached = page.evaluate("async () => (await Promise.all((await caches.keys()).map(async name => (await (await caches.open(name)).keys()).map(request => request.url)))).flat()")
        assert all(url not in cached for url in private_requests)
        assert not any('/api/' in url for url in cached)
        page.context.set_offline(True)
        for _ in range(2):
            font_responses.clear()
            page.reload(wait_until='networkidle')
            page.locator('#sql').wait_for()
            page.wait_for_function("() => document.fonts.check('12px tabler-icons') && [...document.fonts].some(face => face.family === 'tabler-icons' && face.status === 'loaded')")
            assert (200, True) in font_responses
            assert page.locator('.ti').first.evaluate("icon => getComputedStyle(icon, '::before').content") not in ('none', 'normal', '""')
    finally:
        page.context.set_offline(False)
        cdp.detach()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_platform_browser_storage_keeps_sql_without_oversize_results(page_sqlite):
    page = page_sqlite
    state = _hosted_workbench(page)
    state['large_result'] = True
    page.locator('.dbrow[data-db="lab/notes"]').click()
    for index in range(3):
        page.locator('#sql').fill(f'select {index} as large_result')
        with page.expect_response('**/api/db/query'):
            page.locator('#runBtn').click()
    page.locator('#sql').fill('select 77 as latest_protected_draft')
    records = _browser_records(page)
    history = json.loads(records['qy_hist'])
    assert {entry['sql'] for entry in history} >= {f'select {index} as large_result' for index in range(3)}
    assert len(json.dumps(records)) < 2_000_000
    assert 'qy_tabres' not in records
    page.reload(wait_until='networkidle')
    assert page.locator('#sql').input_value() == 'select 77 as latest_protected_draft'
    assert len(state['queries']) == 3
    assert not state['local_requests']




def test_platform_late_assistant_reply_preserves_manual_sql_after_history_reopen(page_sqlite):
    page = page_sqlite
    state = _hosted_workbench(page)
    page.locator('.dbrow[data-db="lab/notes"]').click()
    page.locator('#sql').fill('select 1 as initial_before_stream')
    state['hold_assistant'] = True
    page.get_by_role('button', name='Open SQL assistant', exact=True).click()
    page.get_by_test_id('assistant-input').fill('Generate a query')
    page.get_by_test_id('assistant-input').press('Enter')
    page.get_by_test_id('assistant-stream').wait_for()
    page.locator('#sql').fill('select 88 as manual_during_stream')
    page.get_by_role('button', name='Hide SQL assistant', exact=True).click()
    route, stream = state['held_assistant']
    route.fulfill(content_type='application/x-ndjson', body=stream)
    assert page.locator('#sql').input_value() == 'select 88 as manual_during_stream'
    page.locator('#tabs [aria-selected="true"] .x').click()
    page.locator('#histBtn').click()
    page.get_by_test_id('history-conversations').click()
    page.get_by_test_id('conversation-item').click()
    assert page.locator('#sql').input_value() == 'select 88 as manual_during_stream'
    assert 'Generated SQL' in page.get_by_test_id('assistant-messages').inner_text()
    page.get_by_test_id('assistant-apply').click()
    page.wait_for_function("document.querySelector('#sql').value === 'select 99 as generated'")
    page.get_by_test_id('assistant-restore').click()
    page.wait_for_function("document.querySelector('#sql').value === 'select 88 as manual_during_stream'")
    page.get_by_test_id('assistant-restored').wait_for()
    conversation = next(iter(json.loads(_browser_records(page)['qy_assistant_conversations']).values()))
    assert conversation['sql'] == 'select 88 as manual_during_stream'
    assert len(conversation['checkpoints']) == 1
    assert not state['queries']


def test_platform_closing_tab_during_assistant_stream_keeps_latest_manual_sql(page_sqlite):
    page = page_sqlite
    state = _hosted_workbench(page)
    page.locator('.dbrow[data-db="lab/notes"]').click()
    page.locator('#sql').fill('select 1 as before_cancelled_stream')
    state['hold_assistant'] = True
    page.get_by_role('button', name='Open SQL assistant', exact=True).click()
    page.get_by_test_id('assistant-input').fill('Generate a query')
    page.get_by_test_id('assistant-input').press('Enter')
    page.get_by_test_id('assistant-stream').wait_for()
    page.locator('#sql').fill('select 66 as manual_before_tab_close')
    page.locator('#tabs [aria-selected="true"] .x').click()
    if page.locator('#emptyNewTab').is_visible():
        page.locator('#emptyNewTab').click()
    page.locator('#histBtn').click()
    page.get_by_test_id('history-conversations').click()
    page.get_by_test_id('conversation-item').click()
    assert page.locator('#sql').input_value() == 'select 66 as manual_before_tab_close'
    assert not state['queries']


@pytest.mark.parametrize('cloud_action,status', [('assistant', 403), ('assistant-refresh', 401)])
def test_platform_cloud_failure_does_not_lose_browser_history(page_sqlite, cloud_action, status):
    page = page_sqlite
    state = _hosted_workbench(page, engine='postgres')
    state['cloud_failures'] = {'/api/assistant/chat': status}
    state['refresh_error'] = cloud_action == 'assistant-refresh'
    page.locator('.dbrow[data-db="lab/notes"]').click()
    page.locator('#sql').fill('select 1 as cloud_model_denied')
    page.get_by_role('button', name='Open SQL assistant', exact=True).click()
    page.get_by_test_id('assistant-input').fill('Generate a query')
    page.get_by_test_id('assistant-input').press('Enter')
    page.get_by_test_id('assistant-panel').get_by_role('alert').wait_for()
    page.locator('#sql').fill('select 55 as personal_history_still_available')
    assert any(tab['sql'] == 'select 55 as personal_history_still_available'
               for tab in json.loads(_browser_records(page)['qy_tabs']))
    assert not state['local_requests']
    assert not state['queries']


def test_platform_status_follows_language_toggle_without_connection_controls(page_sqlite):
    page = page_sqlite
    _hosted_workbench(page)
    _open_platform_status(page)
    assert page.get_by_test_id('remote-status').text_content() == 'Remote: Connected'
    assert page.get_by_test_id('companion-status').count() == 0
    assert page.get_by_test_id('personal-storage-status').text_content() == 'History and drafts stay in this browser'
    assert page.get_by_test_id('platform-status').get_by_role('button').count() == 0
    page.locator('.vg-lang-switch').click()
    page.locator('.platform-connection summary[aria-label="工作台连接状态"]').wait_for()
    assert page.get_by_test_id('remote-status').text_content() == '远程：已连接'
    assert page.get_by_test_id('personal-storage-status').text_content() == '历史和草稿仅保留在当前浏览器'
    assert not page.get_by_role('dialog').is_visible()


def test_platform_header_connection_badge_and_group_relative_labels(page_sqlite):
    page = page_sqlite
    state = _hosted_workbench(page)
    badge = page.locator('header .platform-connection summary')
    assert badge.inner_text().strip() == 'Workbench: connected'
    assert not page.get_by_role('button', name='Connect local', exact=True).is_visible()
    row = page.locator('.dbrow[data-db="lab/notes"]')
    assert row.locator('.db-name').inner_text() == 'notes'
    assert row.locator('.db-name').get_attribute('title') == 'lab/notes'
    badge.click()
    assert page.get_by_test_id('remote-status').is_visible()
    assert page.get_by_test_id('personal-storage-status').is_visible()
    badge.click()
    assert not page.get_by_test_id('remote-status').is_visible()
    row.click()
    page.locator('#sql').fill('select 42 as unchanged_identity')
    page.locator('#runBtn').click()
    page.wait_for_function("document.querySelector('#grid')?.textContent.includes('11')")
    assert state['queries'][-1]['resourceId'] == 'remote-notes'


def test_platform_cloud_only_discards_legacy_companion_launch_and_saved_pairing(page_sqlite):
    page = page_sqlite
    page.evaluate('''() => {
      const key = 'qy_platform:' + JSON.stringify([location.origin, 'alpha']) + ':pairing';
      localStorage.setItem(key, JSON.stringify({url: 'http://127.0.0.1:18766', token: 'old-token'}));
    }''')
    state = _hosted_workbench(page, launch_fragment='#quarry_local=http%3A%2F%2F127.0.0.1%3A18766&quarry_code=old-code')
    assert not page.evaluate('location.hash')
    assert not page.evaluate("Object.keys(localStorage).some(key => key.endsWith(':pairing'))")
    assert not state['queries']
    assert not state['local_requests']
    _open_platform_status(page)
    assert page.get_by_test_id('companion-status').count() == 0
    assert page.get_by_role('button', name='Local database management', exact=True).count() == 0
    assert page.get_by_label('Pairing code', exact=True).count() == 0
    assert page.get_by_label('Local address', exact=True).count() == 0
    page.locator('#sql').fill('select 42 as browser_only_draft')
    assert 'browser_only_draft' in json.dumps(_browser_records(page))
    assert not state['local_requests']


def _official_hosted_config(page, *, mode='builtin', refresh='/api/hosted/auth/refresh'):
    auth = {'mode': mode, 'sessionKey': 'quarry.hosted.session.v1' if mode == 'builtin' else 'company.session.v1',
            'refreshPath': refresh, 'loginUrl': '/company/login?return=/quarry/'}
    if mode == 'builtin':
        auth['logoutPath'] = '/api/hosted/auth/logout'
    page.route('**/api/hosted/config', lambda route: route.fulfill(json={'auth': auth, 'apiBase': '/api/db'}))
    return auth


def test_platform_official_builtin_login_failure_success_and_logout(page_sqlite):
    page = page_sqlite
    _official_hosted_config(page)
    calls = []
    def authenticate(route):
        body = route.request.post_data_json
        calls.append((urlparse(route.request.url).path, body))
        if route.request.url.endswith('/logout'):
            route.fulfill(json={'revoked': True})
        elif body.get('password') != 'correct-password':
            route.fulfill(status=401, json={'error': 'Invalid credentials'})
        else:
            route.fulfill(json={'access_token': 'alpha-token', 'refresh_token': 'alpha-refresh', 'expires_in': 3600, 'user': {'id': 'alpha'}})
    page.route('**/api/hosted/auth/**', authenticate)
    state = _hosted_workbench(page, expect_login=True)
    # The existing Console session must not authenticate a standalone hosted image.
    assert page.locator('#sql').count() == 0
    page.get_by_label('Username', exact=True).fill('admin')
    page.get_by_label('Password', exact=True).fill('wrong-password')
    page.get_by_role('button', name='Sign in to Quarry', exact=True).click()
    page.get_by_role('alert').get_by_text('Sign-in failed. Check your username and password.', exact=True).wait_for()
    assert page.get_by_label('Password', exact=True).input_value() == ''
    page.get_by_label('Password', exact=True).fill('correct-password')
    page.get_by_role('button', name='Sign in to Quarry', exact=True).click()
    page.locator('#sql').wait_for()
    page.locator('.dbrow[data-db="lab/notes"]').click()
    page.locator('#sql').fill('select 11 as official_image_query')
    page.locator('#runBtn').click()
    page.wait_for_function("document.querySelector('#grid')?.textContent.includes('11')")
    assert state['queries'][-1]['resourceId'] == 'remote-notes'
    _open_platform_status(page)
    page.get_by_role('button', name='Sign out', exact=True).click()
    page.get_by_role('heading', name='Sign in to Quarry', exact=True).wait_for()
    assert page.evaluate("localStorage.getItem('quarry.hosted.session.v1')") is None
    assert calls[-1] == ('/api/hosted/auth/logout', {'refresh_token': 'alpha-refresh'})
    assert 'password' not in page.url
    assert len(state['queries']) == 1


def test_platform_external_runtime_session_and_configured_refresh(page_sqlite):
    page = page_sqlite
    _official_hosted_config(page, mode='external', refresh='/api/company/refresh')
    page.add_init_script("localStorage.setItem('company.session.v1', JSON.stringify({access_token:'alpha-token',refresh_token:'alpha-refresh',expires_in:3600,user:{id:'alpha'}}))")
    refreshes = []
    page.route('**/api/company/refresh', lambda route: (refreshes.append(route.request.post_data_json), route.fulfill(json={
        'access_token': 'alpha-rotated', 'refresh_token': 'alpha-next', 'expires_in': 3600, 'user': {'id': 'alpha'}})))
    state = _hosted_workbench(page)
    state['expired_live_iam'] = True
    # A cloud request refreshes the configured session without touching the Console session.
    page.locator('.dbrow[data-db="lab/notes"]').click()
    page.get_by_role('button', name='Open SQL assistant', exact=True).click()
    page.get_by_test_id('assistant-input').fill('Generate a query')
    page.get_by_test_id('assistant-input').press('Enter')
    page.wait_for_function("document.querySelector('#sql').value === 'select 99 as generated'")
    assert refreshes == [{'refresh_token': 'alpha-refresh'}]
    assert page.evaluate("JSON.parse(localStorage.getItem('company.session.v1')).access_token") == 'alpha-rotated'
    assert page.evaluate("JSON.parse(localStorage.getItem('ylab.console.session.v1')).access_token") == 'alpha-token'
    assert not state['queries']


@pytest.mark.parametrize('valid', [True, False])
def test_platform_builtin_cli_handoff_opens_fresh_browser_without_login_form(page_sqlite, valid):
    from urllib.parse import urlencode
    page = page_sqlite
    _official_hosted_config(page)
    requests = []
    def consume(route):
        requests.append(route.request.post_data_json)
        if valid:
            route.fulfill(json={'access_token': 'alpha-token', 'refresh_token': 'alpha-refresh', 'expires_in': 3600, 'user': {'id': 'alpha'}})
        else:
            route.fulfill(status=401, json={'error': 'Expired handoff'})
    page.route('**/api/hosted/auth/handoff/consume', consume)
    state = _hosted_workbench(page, expect_login=not valid, launch_fragment='#' + urlencode({
        'quarry_handoff': 'one-use-handoff', 'quarry_local': 'http://127.0.0.1:18766', 'quarry_code': 'pair-fixture'}))
    assert requests == [{'code': 'one-use-handoff'}]
    assert not page.evaluate('location.hash')
    assert not state['queries']
    if valid:
        assert page.get_by_role('heading', name='Sign in to Quarry', exact=True).count() == 0
        assert page.locator('.platform-connection > summary').inner_text().strip() == 'Workbench: connected'
        page.locator('#sql').fill('select 42 as handoff_browser_document')
        assert not state['local_requests']
        assert 'handoff_browser_document' in json.dumps(_browser_records(page))
    else:
        page.get_by_text('The automatic sign-in link expired or belongs to another account. Reopen the workbench from the Console.', exact=True).wait_for()
        assert not state['local_requests']
        assert page.get_by_label('Pairing code', exact=True).count() == 0


def test_platform_external_anonymous_entry_uses_configured_login_link(page_sqlite):
    page = page_sqlite
    _official_hosted_config(page, mode='external')
    state = _hosted_workbench(page, expect_login=True)
    assert page.get_by_role('link', name='Continue to sign in', exact=True).get_attribute('href') == '/company/login?return=/quarry/'
    assert page.get_by_label('Password', exact=True).count() == 0
    assert page.locator('#sql').count() == 0
    assert not state['queries']


def test_standalone_keeps_local_queries_independent_of_hosted_auth(page_sqlite):
    page = page_sqlite
    config_requests = []
    page.route('**/api/hosted/config', lambda route: (config_requests.append(route.request.url), route.fulfill(status=500)))
    page.evaluate("localStorage.setItem('quarry.hosted.session.v1', JSON.stringify({access_token:'foreign-token',refresh_token:'foreign-refresh',user:{id:'foreign-user'}}))")
    page.reload(wait_until='networkidle')
    _select_sqlite(page)
    page.locator('#sql').fill('select 37 as independent_local_query')
    page.locator('#runBtn').click()
    page.wait_for_function("document.querySelector('#grid')?.textContent.includes('37')")
    assert not config_requests
    assert not page.locator('.hosted-login').is_visible()
    assert not page.locator('.platform-connection').is_visible()


def test_platform_rejects_cross_origin_runtime_auth_without_using_console_session(page_sqlite):
    page = page_sqlite
    page.route('**/api/hosted/config', lambda route: route.fulfill(json={
        'auth': {'mode': 'builtin', 'sessionKey': 'quarry.hosted.session.v1', 'refreshPath': 'https://untrusted.invalid/refresh'},
        'apiBase': '/api/db'}))
    state = _hosted_workbench(page, expect_login=True)
    page.get_by_text('The hosted service is unavailable. Try again when it is reachable.', exact=True).wait_for()
    assert page.get_by_label('Password', exact=True).count() == 0
    assert page.locator('#sql').count() == 0
    assert not state['queries']
    assert not state['local_requests']


def test_platform_builtin_handoff_never_replaces_another_browser_account(page_sqlite):
    page = page_sqlite
    _official_hosted_config(page)
    page.add_init_script("localStorage.setItem('quarry.hosted.session.v1', JSON.stringify({access_token:'beta-token',refresh_token:'beta-refresh',expires_in:3600,user:{id:'beta'}}))")
    page.route('**/api/hosted/auth/handoff/consume', lambda route: route.fulfill(json={
        'access_token': 'alpha-token', 'refresh_token': 'alpha-refresh', 'expires_in': 3600, 'user': {'id': 'alpha'}}))
    state = _hosted_workbench(page, launch_fragment='#quarry_handoff=another-account-code')
    assert not page.evaluate('location.hash')
    saved = page.evaluate("JSON.parse(localStorage.getItem('quarry.hosted.session.v1'))")
    assert saved['user']['id'] == 'beta'
    assert saved['access_token'] == 'beta-token'
    assert not state['queries']
    assert not state['local_requests']


def _native_personal_workbench(page, *, unavailable=False, launch_code=None, state=None, url=None):
    state = state or {'revision': 0, 'value': None, 'unavailable': unavailable, 'writes': [], 'launches': []}

    def document(route):
        if route.request.resource_type != 'document':
            route.continue_()
            return
        response = route.fetch()
        route.fulfill(response=response, body=response.text().replace(
            '<head>', '<head><meta name="quarry-mode" content="native">'
            '<meta name="quarry-workbench-scope" content="native-fixture">', 1))

    def personal(route):
        if route.request.method == 'GET' and state['unavailable']:
            route.fulfill(status=503, json={'error': 'Storage unavailable'})
            return
        if route.request.method == 'POST':
            body = route.request.post_data_json
            state['writes'].append(body)
            if body['revision'] != state['revision']:
                route.fulfill(status=409, json={'error': 'Revision conflict'})
                return
            state['revision'] += 1
            state['value'] = body['value']
        route.fulfill(json={'revision': state['revision'], 'value': state['value']})

    def session(route):
        if route.request.method == 'POST':
            state['launches'].append(route.request.post_data_json)
        route.fulfill(status=204)

    page.route('**/quarry/**', document)
    page.route('**/api/workbench/session', session)
    page.route('**/api/personal', personal)
    if launch_code:
        page.evaluate("code => location.hash = 'quarry_workbench=' + code", launch_code)
    if url:
        # The saved workbench reopens the selected database in another window.
        page.goto(url, wait_until='domcontentloaded')
        page.locator('#tbl-panel [data-t="entries"]').wait_for()
    else:
        page.reload(wait_until='domcontentloaded')
        _select_sqlite(page)
    return state


def _second_native_window(page, state):
    """Another browser window of the same native workbench (same origin and scope)."""
    other = page.context.new_page()
    other._console_errors = []
    other.on("console", lambda m: m.type == "error" and other._console_errors.append(m.text))
    other.on("pageerror", lambda e: other._console_errors.append(str(e)))
    _native_personal_workbench(other, state=state, url=page.url)
    return other


def _saved_tab_sql(state):
    return sorted(tab['sql'] for tab in json.loads(state['value']['values']['qy_tabs']))


def _tab_labels(page):
    return sorted(page.locator('.tab[data-i] .lbl').all_inner_texts())


def test_native_workbench_records_reopen_from_sqlite_without_browser_records(page_sqlite):
    page = page_sqlite
    state = _native_personal_workbench(page, launch_code='one-use-fixture')
    assert state['launches'] == [{'code': 'one-use-fixture'}]
    assert '#quarry_workbench=' not in page.url
    sql = 'select 12 as saved_native_draft'
    with page.expect_response(lambda response: response.url.endswith('/api/personal') and response.request.method == 'POST'):
        page.locator('#sql').fill(sql)
    assert any(tab['sql'] == sql for tab in json.loads(state['value']['values']['qy_tabs']))
    page.wait_for_function("localStorage.getItem('qy_native:native-fixture:recovery') === null")
    assert not page.get_by_test_id('native-records-status').count()
    page.evaluate("localStorage.clear(); sessionStorage.clear();")
    page.reload(wait_until='domcontentloaded')
    page.wait_for_function("sql => document.querySelector('#sql')?.value === sql", arg=sql)
    assert len(state['launches']) == 1


def _large_native_personal_workbench(page, saved_key):
    # Keep the simulated legacy document in the browser so Playwright does not
    # transfer it over the test-control channel during the app's fetch timeout.
    page.add_init_script("""
      (() => {
        const savedKey = __SAVED_KEY__;
        const limit = 16 * 1024 * 1024;
        const text = '界'.repeat(Math.floor(limit / 3) - 10000);
        const legacy = JSON.stringify(savedKey === 'qy_hist' ? ['-- ' + text] : { cached_rows: text });
        let revision = 0;
        let value = { values: { [savedKey]: legacy, qy_tabres: '[]' } };
        const writes = window.nativeRecordWrites = [];
        const originalFetch = window.fetch.bind(window);
        window.fetch = async (url, options) => {
          if (url !== '/api/personal') return originalFetch(url, options);
          if (options?.method !== 'POST') return Response.json({ revision, value });
          const body = JSON.parse(options.body);
          const bytes = new TextEncoder().encode(JSON.stringify(body.value)).length;
          const values = body.value.values;
          const ok = bytes <= limit && body.revision === revision;
          writes.push({
            sql: JSON.parse(values.qy_tabs ?? '[]')[Number(values.qy_ati ?? 0)]?.sql,
            retained: values[savedKey] === legacy,
            hasResults: Object.hasOwn(values, 'qy_tabres') || Object.hasOwn(values, 'qy_result'),
            revision: body.revision,
            bytes,
            ok,
          });
          if (!ok) return Response.json({}, { status: bytes > limit ? 413 : 409 });
          value = body.value;
          return Response.json({ revision: ++revision });
        };
      })();
    """.replace("__SAVED_KEY__", json.dumps(saved_key)))
    _native_personal_workbench(page)


def _wait_for_large_native_save(page, sql):
    page.wait_for_function("sql => window.nativeRecordWrites.some(w => w.sql === sql)", arg=sql)
    return page.evaluate("sql => window.nativeRecordWrites.find(w => w.sql === sql)", sql)


def test_native_workbench_large_save_prioritizes_drafts_over_results(page_sqlite):
    page = page_sqlite
    _large_native_personal_workbench(page, 'qy_result')
    editor = page.locator('#sql')
    sql = 'select 13 as compatible_large_document'
    editor.fill(sql)
    compatible = _wait_for_large_native_save(page, sql)
    assert compatible['ok'] and compatible['retained'] and compatible['bytes'] > 2 * 1024 * 1024

    sql = 'select 14 -- ' + '界' * 15_000
    editor.fill(sql)
    trimmed = _wait_for_large_native_save(page, sql)
    assert trimmed['ok'] and not trimmed['hasResults']
    assert editor.input_value() == sql


def test_native_workbench_oversized_draft_can_resume_saving(page_sqlite):
    page = page_sqlite
    _large_native_personal_workbench(page, 'qy_hist')
    editor = page.locator('#sql')
    sql = 'select 15 as save_before_oversize'
    editor.fill(sql)
    previous = _wait_for_large_native_save(page, sql)
    assert previous['ok'] and previous['retained']
    previous_writes = page.evaluate("window.nativeRecordWrites.length")

    sql = 'select 16 -- ' + '界' * 15_000
    editor.fill(sql)
    page.get_by_test_id('native-records-status').click()
    page.get_by_text('Workbench records exceed 16 MiB. Shorten drafts or export recovery before closing.', exact=True).wait_for()
    assert page.evaluate("window.nativeRecordWrites.length") == previous_writes
    assert editor.input_value() == sql
    assert sql in page.evaluate("sessionStorage.getItem('qy_native:native-fixture:recovery')")

    shorter_sql = 'select 17 as retry_after_shrinking'
    editor.fill(shorter_sql)
    retried = _wait_for_large_native_save(page, shorter_sql)
    assert retried['ok'] and retried['retained']
    assert retried['revision'] == previous['revision'] + 1
    page.get_by_test_id('native-records-status').wait_for(state='detached')


def test_native_workbench_failed_read_keeps_recovery_without_writing_sqlite(page_sqlite):
    page = page_sqlite
    state = _native_personal_workbench(page, unavailable=True)
    sql = 'select 19 as retained_after_failed_read'
    page.locator('#sql').fill(sql)
    page.get_by_test_id('native-records-status').click()
    page.get_by_text('Cannot access saved workbench records. Your changes are held for recovery.', exact=True).wait_for()
    assert sql in page.evaluate("localStorage.getItem('qy_native:native-fixture:recovery')")
    assert not state['writes']
    state['unavailable'] = False
    with page.expect_response(lambda response: response.url.endswith('/api/personal') and response.request.method == 'POST'):
        page.reload(wait_until='domcontentloaded')
    page.wait_for_function("sql => document.querySelector('#sql')?.value === sql", arg=sql)
    assert any(sql in body['value']['values']['qy_tabs'] for body in state['writes'])


def test_native_workbench_reopen_uses_newer_records_when_recovery_adds_no_content(page_sqlite):
    page = page_sqlite
    state = _native_personal_workbench(page)
    sql = 'select 22 as saved_in_newer_workbench'
    with page.expect_response(lambda response: response.url.endswith('/api/personal') and response.request.method == 'POST'):
        page.locator('#sql').fill(sql)
    page.wait_for_function("localStorage.getItem('qy_native:native-fixture:recovery') === null")
    saved = state['value']['values']
    tabs = json.loads(saved['qy_tabs'])
    draft = {**next(tab for tab in tabs if tab['sql'] == sql), 'visited': 0}
    # A different window only changed navigation before it went away. Its
    # older document lacks the newer window's additional tab.
    recovered = {**saved, 'qy_tabs': json.dumps([draft]), 'qy_ati': '0',
                 'qy_tabres': '[null]', 'qy_hist': '[]', 'qy_collapsed': '{}'}
    tabs.append({**draft, 'id': 't999', 'sql': 'select 23 as another_saved_tab'})
    state['value']['values'] = {**saved, 'qy_tabs': json.dumps(tabs)}
    recovery = {'values': recovered, 'revision': state['revision'], 'dirty': True}
    state['revision'] += 1
    newer_revision = state['revision']
    page.evaluate("""recovery => {
      const key = 'qy_native:native-fixture:recovery';
      sessionStorage.removeItem(key);
      localStorage.setItem(key, JSON.stringify(recovery));
    }""", recovery)
    page.reload(wait_until='domcontentloaded')
    page.wait_for_function("sql => document.querySelector('#sql')?.value === sql", arg=sql)
    page.wait_for_function("""revision => {
      const raw = localStorage.getItem('qy_native:native-fixture:recovery');
      return raw === null || JSON.parse(raw).revision >= revision;
    }""", arg=newer_revision)
    assert not page.get_by_test_id('native-records-status').count()
    assert 'another_saved_tab' in state['value']['values']['qy_tabs']


def test_native_workbench_conflict_keeps_draft_and_loads_saved_copy_explicitly(page_sqlite):
    page = page_sqlite
    state = _native_personal_workbench(page)
    saved_sql = 'select 20 as saved_elsewhere'
    with page.expect_response(lambda response: response.url.endswith('/api/personal') and response.request.method == 'POST'):
        page.locator('#sql').fill(saved_sql)
    page.wait_for_function("localStorage.getItem('qy_native:native-fixture:recovery') === null")

    # Another window edited the same tab's SQL differently.
    other_sql = 'select 24 as edited_in_other_window'
    state['value'] = json.loads(json.dumps(state['value']).replace(saved_sql, other_sql))
    state['revision'] += 1
    unsaved_sql = 'select 21 as current_draft'
    with page.expect_response(lambda response: response.url.endswith('/api/personal') and response.status == 409):
        page.locator('#sql').fill(unsaved_sql)
    page.get_by_test_id('native-records-status').click()
    page.get_by_text('Another window saved newer records. Your changes are held for recovery.', exact=True).wait_for()
    assert page.locator('#sql').input_value() == unsaved_sql

    # Another window writes its own recovery to the shared browser slot.
    other = page.evaluate("""() => {
      const key = 'qy_native:native-fixture:recovery';
      const saved = JSON.parse(sessionStorage.getItem(key));
      saved.values.qy_tabs = saved.values.qy_tabs.replace('current_draft', 'other_window_draft');
      const serialized = JSON.stringify(saved);
      localStorage.setItem(key, serialized);
      return serialized;
    }""")
    page.reload(wait_until='domcontentloaded')
    page.wait_for_function("sql => document.querySelector('#sql')?.value === sql", arg=unsaved_sql)
    page.get_by_test_id('native-records-status').click()
    with page.expect_download() as download:
        page.get_by_role('button', name='Export personal recovery', exact=True).click()
    assert unsaved_sql in download.value.path().read_text()
    page.once('dialog', lambda dialog: dialog.accept())
    page.get_by_role('button', name='Load saved workbench', exact=True).click()
    page.wait_for_function("sql => document.querySelector('#sql')?.value === sql", arg=other_sql)
    assert not page.get_by_test_id('native-records-status').count()
    assert page.evaluate("localStorage.getItem('qy_native:native-fixture:recovery')") == other
    assert all(tab['sql'] != unsaved_sql for tab in json.loads(state['value']['values']['qy_tabs']))


@pytest.mark.parametrize('transport', ['broadcast', 'storage'])
def test_native_workbench_windows_sync_saved_tabs_without_conflict(page_sqlite, transport):
    page = page_sqlite
    if transport == 'storage':
        page.context.add_init_script('window.BroadcastChannel = undefined;')
    state = _native_personal_workbench(page)
    first_sql = 'select 30 as first_window'
    with page.expect_response(lambda response: response.url.endswith('/api/personal') and response.request.method == 'POST'):
        page.locator('#sql').fill(first_sql)
    other = _second_native_window(page, state)
    try:
        other.wait_for_function("sql => document.querySelector('#sql')?.value === sql", arg=first_sql)
        # The second window opens another tab and saves first.
        second_sql = 'select 31 as second_window'
        other.locator('#tabAdd').click()
        with other.expect_response(lambda response: response.url.endswith('/api/personal') and response.status == 200):
            other.locator('#sql').fill(second_sql)
        page.wait_for_function("() => document.querySelectorAll('.tab[data-i]').length === 2")
        assert page.locator('#sql').input_value() == first_sql

        # The first window saves next without a revision conflict.
        edited_sql = 'select 32 as first_window_again'
        with page.expect_response(lambda response: response.url.endswith('/api/personal') and response.status == 200):
            page.locator('#sql').fill(edited_sql)
        other.wait_for_function("() => [...document.querySelectorAll('.tab[data-i] .lbl')].some((tab) => tab.textContent.includes('select 32'))")
        assert other.locator('#sql').input_value() == second_sql
        assert _saved_tab_sql(state) == sorted([edited_sql, second_sql])
        assert _tab_labels(page) == _tab_labels(other) == ['select 31', 'select 32']
        other.wait_for_function("() => localStorage.getItem('qy_native:native-fixture:recovery') === null")
        assert state['revision'] == len(state['writes'])  # every save was accepted
        for window in (page, other):
            assert not window.get_by_test_id('native-records-status').count()
        assert not [e for e in other._console_errors if 'Failed to load resource' not in e and 'net::ERR_' not in e]
    finally:
        other.close()


def test_native_workbench_rejected_save_merges_other_window_tab(page_sqlite):
    page = page_sqlite
    state = _native_personal_workbench(page)
    saved_sql = 'select 33 as this_window'
    with page.expect_response(lambda response: response.url.endswith('/api/personal') and response.request.method == 'POST'):
        page.locator('#sql').fill(saved_sql)
    page.wait_for_function("localStorage.getItem('qy_native:native-fixture:recovery') === null")
    # A window in another browser (no notification) saved an additional tab.
    values = state['value']['values']
    tabs = json.loads(values['qy_tabs'])
    other_tab = {**tabs[0], 'id': 't900', 'sql': 'select 34 as other_browser'}
    state['value'] = {'values': {**values, 'qy_tabs': json.dumps([*tabs, other_tab]),
                                 'qy_tabres': json.dumps([*json.loads(values.get('qy_tabres', '[]')), None])}}
    state['revision'] += 1
    draft = 'select 35 as merged_draft'
    accepted = lambda response: (response.url.endswith('/api/personal') and
                                 response.request.method == 'POST' and response.status == 200)
    with page.expect_response(accepted):
        page.locator('#sql').fill(draft)
    assert [write['revision'] for write in state['writes'][-2:]] == [1, 2]  # rejected, then merged
    page.wait_for_function("() => document.querySelectorAll('.tab[data-i]').length === 2")
    assert page.locator('#sql').input_value() == draft
    assert _saved_tab_sql(state) == sorted([draft, 'select 34 as other_browser'])
    assert not page.get_by_test_id('native-records-status').count()


def test_native_workbench_collision_keeps_active_result_and_request_with_its_tab(page_sqlite):
    page = page_sqlite
    state = _native_personal_workbench(page)
    saved = lambda response: (response.url.endswith('/api/personal') and
                              response.request.method == 'POST' and response.status == 200)
    with page.expect_response(saved):
        page.locator('#sql').fill('select 1 as initial_tab')
    page.wait_for_function("() => localStorage.getItem('qy_native:native-fixture:recovery') === null")
    local_sql = 'select 81 as local_only'
    remote_sql = 'select 82 as remote_only'
    collision = False

    def save_with_collision(route):
        nonlocal collision
        if route.request.method == 'POST' and not collision:
            submitted = json.loads(route.request.post_data_json['value']['values']['qy_tabs'])
            new = next((tab for tab in submitted if tab['sql'] == local_sql), None)
            if new:
                # Simulate a different tab saved under the same id.
                values = state['value']['values']
                tabs = json.loads(values['qy_tabs'])
                state['value'] = {'values': {**values, 'qy_tabs': json.dumps([*tabs, {**new, 'sql': remote_sql}])}}
                state['revision'] += 1
                collision = True
        route.fallback()

    page.route('**/api/personal', save_with_collision)
    page.evaluate("""() => {
      const fetch = window.fetch.bind(window);
      window.fetch = async (url, options) => {
        if (url === '/api/query') await new Promise(resolve => { window.releaseNativeRun = resolve; });
        return fetch(url, options);
      };
    }""")
    with page.expect_response(saved):
        page.locator('#tabAdd').click()
        page.locator('#sql').fill(local_sql)
        page.locator('#runBtn').click()
    assert collision
    remote_tab = page.locator('.tab[data-i]').filter(has_text='select 82')
    remote_tab.wait_for()
    assert page.locator('#sql').input_value() == local_sql
    page.wait_for_function("() => typeof window.releaseNativeRun === 'function'")
    page.evaluate("window.releaseNativeRun()")
    page.locator('#grid th').filter(has_text='local_only').wait_for()
    assert _col_values(page) == ['81']
    with page.expect_download() as exported:
        page.locator('#csvBtn').click()
    assert 'local_only' in exported.value.path().read_text()
    remote_tab.click()
    assert page.locator('#sql').input_value() == remote_sql
    assert page.locator('#grid tbody tr').count() == 0


def test_native_workbench_remote_replacement_stashes_draft_and_revalidates_target(page_sqlite):
    page = page_sqlite
    state = _native_personal_workbench(page)
    draft = 'select 48 as never_run_draft'
    with page.expect_response(lambda response: response.url.endswith('/api/personal') and
                              response.request.method == 'POST' and response.status == 200):
        page.locator('#sql').fill(draft)
    page.wait_for_function("() => localStorage.getItem('qy_native:native-fixture:recovery') === null")
    assert page.locator('#esw .ep.on').get_attribute('data-env') != 'prod'
    origin = page.url.split('/quarry/')[0]
    tree = page.request.get(origin + '/api/connections').json()
    notes = next(item for group in tree['groups'] for item in group['items'] if item['db'] == 'notes')
    production = next(env for env in notes['envs'] if env['env'] == 'prod')
    values = state['value']['values']
    tabs = json.loads(values['qy_tabs'])
    index = int(values['qy_ati'])
    replacement_sql = 'select note from entries where id = 1'
    tabs[index].update(env='prod', sql=replacement_sql, targetId=production.get('targetId'),
                       sqlRevision=tabs[index].get('sqlRevision', 0) + 1)
    state['value'] = {'values': {**values, 'qy_tabs': json.dumps(tabs)}}
    state['revision'] += 1

    queries = []
    page.on('request', lambda request: queries.append(request.post_data_json) if request.url.endswith('/api/query') else None)
    page.evaluate("""revision => {
      const channel = new BroadcastChannel('qy_native:native-fixture:saved');
      channel.postMessage({ revision });
      channel.close();
    }""", state['revision'])
    page.wait_for_function("sql => document.querySelector('#sql')?.value === sql", arg=replacement_sql)
    page.locator('#esw .ep.on[data-env="prod"]').wait_for()
    assert not queries
    page.locator('#histBtn').click()
    page.get_by_text(draft, exact=True).wait_for()
    page.keyboard.press('Escape')
    with page.expect_response(lambda response: response.url.endswith('/api/query')):
        page.locator('#expBtn').click()
    assert queries[-1]['env'] == 'prod'
    assert queries[-1]['sql'].startswith('EXPLAIN QUERY PLAN ')
    _run_sql(page, replacement_sql)
    page.get_by_text('prod note 1', exact=True).wait_for()


_PREVIEW_SVG = '<svg xmlns="http://www.w3.org/2000/svg" width="64" height="48"><rect width="64" height="48" fill="steelblue"/></svg>'


def _result_image_mode(page, column):
    return page.get_by_role('button', name=f'{column} display', exact=True)


def _set_result_image_mode(page, column, image):
    _result_image_mode(page, column).click()
    page.locator('.result-image-mode-menu:popover-open').get_by_role(
        'button', name='Load images' if image else 'Text', exact=True).click()


def _enable_result_images(page, column):
    _set_result_image_mode(page, column, True)


def test_result_images_preview_modes_sort_export_and_tab_isolation(page_sqlite):
    from playwright.sync_api import expect
    page = page_sqlite
    _select_sqlite(page)
    requests = []

    def serve(route):
        requests.append((route.request.url, route.request.headers.get('referer')))
        route.fulfill(content_type='image/svg+xml', body=_PREVIEW_SVG)

    page.route('https://images.example/**', serve)
    first = 'https://images.example/first?filename=app.png&signature=abc%2Fdef&expires=123'
    second = 'https://images.example/second.png'
    sql = f"select 2 as id, '{first}' as icon_url, 'https://images.example/other.png' as other union all select 1, '{second}', null"
    _run_sql(page, sql)
    expect(page.locator('#grid img')).to_have_count(0)
    mode = _result_image_mode(page, 'icon_url')
    expect(mode).to_have_attribute('data-enabled', 'false')
    mode.hover()
    mode.click()
    menu = page.locator('.result-image-mode-menu:popover-open')
    expect(menu.get_by_role('button', name='Text', exact=True)).to_have_attribute('aria-pressed', 'true')
    page.keyboard.press('Escape')
    expect(menu).to_have_count(0)
    assert requests == []
    expect(page.locator('#grid img')).to_have_count(0)
    _enable_result_images(page, 'icon_url')
    expect(page.locator('#grid img')).to_have_count(2)
    assert sorted(requests) == [(first, None), (second, None)]
    opener = page.get_by_role('button', name='Enlarge image').first
    opener.click()
    dialog = page.get_by_role('dialog', name='Image preview')
    expect(dialog.locator('img')).to_be_visible()
    expect(dialog.get_by_role('link', name='Open original')).to_have_attribute('href', first)
    expect(dialog.get_by_role('link', name='Open original')).to_have_attribute('rel', 'noopener noreferrer')
    page.evaluate("window.__copied = ''; navigator.clipboard.writeText = async text => { window.__copied = text; }")
    dialog.get_by_role('button', name='Copy URL').click()
    assert page.evaluate('window.__copied') == first
    page.keyboard.press('Escape')
    expect(dialog).to_have_count(0)
    expect(opener).to_be_focused()
    # Click the column name; the adjacent select handles its own clicks.
    page.locator('#grid th[data-i="0"]').click(position={'x': 15, 'y': 12})
    expect(page.locator('#grid .result-image-url').first).to_have_text(second)
    with page.expect_download() as download:
        page.locator('#jsonBtn').click()
    exported = json.loads(open(download.value.path()).read())
    assert [row['icon_url'] for row in exported] == [second, first]
    _set_result_image_mode(page, 'icon_url', False)
    expect(page.locator('#grid img')).to_have_count(0)
    _enable_result_images(page, 'icon_url')
    _run_sql(page, sql)
    expect(page.locator('#grid img')).to_have_count(0)
    _enable_result_images(page, 'icon_url')
    page.locator('#tabAdd').click()
    _run_sql(page, f"select '{second}' as icon_url")
    expect(page.locator('#grid img')).to_have_count(0)
    page.locator('#tabs .tab').first.click()
    expect(page.locator('#grid img')).to_have_count(2)
    page.reload(wait_until='domcontentloaded')
    expect(mode).to_have_attribute('data-enabled', 'true')
    expect(page.locator('#grid img')).to_have_count(2)
    _set_result_image_mode(page, 'icon_url', False)
    page.reload(wait_until='domcontentloaded')
    expect(mode).to_have_attribute('data-enabled', 'false')
    expect(page.locator('#grid img')).to_have_count(0)


def test_result_images_lazy_load_failure_timeout_and_retry(page_sqlite):
    from playwright.sync_api import expect
    page = page_sqlite
    diagnostic_messages = []

    def capture_diagnostic(message):
        if message.type == 'info' and message.text.startswith('[Quarry images]'):
            diagnostic_messages.append((message.args[2].json_value(), json.loads(message.args[3].json_value())))

    page.on('console', capture_diagnostic)
    _select_sqlite(page)
    requests, held = [], []
    recovered = False

    def respond(route):
        requests.append(route.request.url)
        if '/slow' in route.request.url:
            held.append(route)
        elif '/flaky' in route.request.url and requests.count(route.request.url) == 1:
            route.fulfill(content_type='text/html', body='<html>temporarily unavailable</html>')
        elif '/bad' in route.request.url and not recovered:
            route.fulfill(content_type='text/html', body='<html>expired</html>')
        else:
            route.fulfill(content_type='image/svg+xml', body=_PREVIEW_SVG)

    page.route('https://images.example/**', respond)
    page.select_option('#maxRows', '100')
    _run_sql(page, "select id, 'https://images.example/' || id || '.png' AS image_url from entries order by id")
    _enable_result_images(page, 'image_url')
    page.wait_for_function("document.querySelector('#grid img')?.naturalWidth === 64")
    assert 'https://images.example/100.png' not in requests
    assert not diagnostic_messages
    page.evaluate("sessionStorage.setItem('qy_debug_images', '1')")
    page.locator('#grid').evaluate('el => el.scrollTop = el.scrollHeight')
    page.locator('#grid tbody tr').last.locator('img').wait_for()
    assert 'https://images.example/100.png' in requests
    page.locator('#loadMoreBtn').click()
    expect(page.locator('#grid tbody tr')).to_have_count(200)
    expect(page.locator('#grid img')).to_have_count(0)
    assert 'https://images.example/101.png' not in requests
    flaky = 'https://images.example/flaky.png'
    _run_sql(page, f"select '{flaky}' as avatar_url")
    with page.expect_console_message(predicate=lambda message: (
        message.text.startswith('[Quarry images]')
        and ' loaded ' in message.text
        and '"attempt":1' in message.text
    )):
        _enable_result_images(page, 'avatar_url')
    page.wait_for_function("document.querySelector('#grid img')?.naturalWidth === 64")
    assert requests.count(flaky) == 2

    _run_sql(page, "select 'https://images.example/bad.png' as avatar_url")
    _enable_result_images(page, 'avatar_url')
    retry = page.get_by_role('button', name='Retry image', exact=True)
    expect(retry).to_be_visible()
    assert requests.count('https://images.example/bad.png') == 2
    expect(page.locator('#grid td[data-v="https://images.example/bad.png"]')).to_be_visible()
    recovered = True
    retry.click()
    page.wait_for_function("document.querySelector('#grid img')?.naturalWidth === 64")
    page.clock.install()
    _run_sql(page, "select 'https://images.example/slow.png' as avatar_url")
    slow = 'https://images.example/slow.png'
    with page.expect_request(slow):
        _enable_result_images(page, 'avatar_url')
    page.clock.run_for(15_100)
    expect(page.locator('#grid img')).to_have_count(0)
    with page.expect_request(slow, timeout=5000):
        page.clock.run_for(1100)
    page.clock.run_for(15_100)
    expect(retry).to_be_visible()
    expect(page.locator('#grid img')).to_have_count(0)
    assert requests.count(slow) == 2
    assert any(event == 'browser error' for event, _ in diagnostic_messages)
    assert any(event == 'timed out' for event, _ in diagnostic_messages)
    assert {details['mode'] for event, details in diagnostic_messages if event == 'retrying'} == {'automatic', 'manual'}
    assert all('images.example' not in str(details) for _, details in diagnostic_messages)
    for route in held:
        try:
            route.abort()
        except Exception:
            pass


def test_result_image_diagnostics_link_thumbnail_grid_and_page_lifecycles(page_sqlite):
    page = page_sqlite
    _select_sqlite(page)
    events = []

    def capture(message):
        if message.type == 'info' and message.text.startswith('[Quarry images]'):
            events.append((message.args[2].json_value(), json.loads(message.args[3].json_value())))

    page.on('console', capture)
    page.evaluate("sessionStorage.setItem('qy_debug_images', '1')")
    url = 'https://images.example/icon.png?signature=private-test-value'
    page.route(url, lambda route: route.fulfill(content_type='image/svg+xml', body=_PREVIEW_SVG))
    _run_sql(page, f"select '{url}' as icon_url")

    with page.expect_console_message(predicate=lambda message: '[Quarry images]' in message.text and ' loaded ' in message.text):
        _enable_result_images(page, 'icon_url')
    loaded = next(details for event, details in events if event == 'loaded')
    assert loaded['row'] == loaded['column'] == 1
    assert loaded['previousStatus'] == 'loading'
    assert any(event == 'started' and details['thumbnail'] == loaded['thumbnail']
               and details['page'] == loaded['page'] for event, details in events)
    assert any(event == 'result grid changed' and details['state'] == 'ready'
               and details['previewColumns'] == 1 for event, details in events)

    page.locator('#grid img').dispatch_event('error')
    page.wait_for_function("document.querySelector('#grid img')?.naturalWidth === 64")
    failed = next(details for event, details in events if event == 'browser error')
    assert failed['previousStatus'] == 'ready'
    assert (failed['thumbnail'], failed['page']) == (loaded['thumbnail'], loaded['page'])

    with page.expect_console_message(predicate=lambda message: 'thumbnail removed' in message.text):
        _set_result_image_mode(page, 'icon_url', False)
    removed = next(details for event, details in events if event == 'thumbnail removed')
    assert (removed['thumbnail'], removed['page']) == (loaded['thumbnail'], loaded['page'])

    with page.expect_console_message(predicate=lambda message: ' page loaded ' in message.text):
        page.reload()
    reopened = next(details for event, details in events if event == 'page loaded')
    assert reopened['page'] != loaded['page']
    assert reopened['navigation'] == 'reload'
    assert all(url not in str(details) and 'private-test-value' not in str(details)
               for _, details in events)


def test_result_images_enlarge_and_keep_signed_urls_distinct(page_sqlite):
    page = page_sqlite
    _select_sqlite(page)
    requests = []

    def serve(route):
        requests.append(route.request.url)
        route.fulfill(content_type='image/svg+xml', body=_PREVIEW_SVG)

    page.route('https://images.example/**', serve)
    first = 'https://images.example/icon.png?signature=first%2Fone'
    second = 'https://images.example/icon.png?signature=second%2Ftwo'
    _run_sql(page, f"select '{first}' as icon_url")
    _enable_result_images(page, 'icon_url')
    page.get_by_role('button', name='Enlarge image').click()
    page.wait_for_function("document.querySelector('#imagePreview img')?.naturalWidth === 64")
    assert set(requests) == {first}
    page.keyboard.press('Escape')
    _run_sql(page, f"select '{second}' as icon_url")
    _enable_result_images(page, 'icon_url')
    page.wait_for_function("document.querySelector('#grid img')?.naturalWidth === 64")
    assert set(requests) == {first, second}


def test_result_image_dropdown_filters_links_and_loads_without_cors(page_sqlite):
    from playwright.sync_api import expect
    page = page_sqlite
    _select_sqlite(page)
    requests = []

    def serve(route):
        requests.append(route.request.url)
        route.fulfill(content_type='image/svg+xml', body=_PREVIEW_SVG)

    page.route('https://images.example/**', serve)
    _run_sql(page, """select 'https://images.example/icon.png' as icon,
      'http://images.example/plain.png' as insecure,
      'https://images.example/no-extension' as plain""")
    page.locator('#grid tbody .rownum').click()
    expect(page.locator('.vg-modal')).to_contain_text('https://images.example/icon.png')
    expect(page.locator('.vg-modal img')).to_have_count(0)
    page.keyboard.press('Escape')
    for column in ('insecure', 'plain'):
        _result_image_mode(page, column).click()
        menu = page.locator('.result-image-mode-menu:popover-open')
        expect(menu.get_by_role('button')).to_have_count(1)
        expect(menu.get_by_role('button', name='Text', exact=True)).to_have_attribute('aria-pressed', 'true')
        page.keyboard.press('Escape')
    assert requests == []
    _enable_result_images(page, 'icon')
    page.locator('#grid .result-image-thumb').first.scroll_into_view_if_needed()
    page.wait_for_function("document.querySelector('#grid img')?.naturalWidth === 64")
    assert requests == ['https://images.example/icon.png']


def test_result_image_url_text_keeps_existing_double_click_actions(page_sqlite):
    from playwright.sync_api import expect
    page = page_sqlite
    _select_sqlite(page)
    short = 'https://images.example/plain.png'
    long = 'https://images.example/image.png?signature=' + 'a' * 80
    page.route('https://images.example/**', lambda route: route.fulfill(
        content_type='image/svg+xml', body=_PREVIEW_SVG))
    _run_sql(page, f"select '{short}' as value union all select '{long}'")
    _enable_result_images(page, 'value')
    page.evaluate("window.__copied = ''; navigator.clipboard.writeText = async text => { window.__copied = text; }")
    page.locator('#grid .result-image-url').first.dblclick()
    assert page.evaluate('window.__copied') == short
    expect(page.locator('.vg-modal')).to_have_count(0)
    page.locator('#grid .result-image-url').last.dblclick()
    expect(page.locator('.vg-modal pre')).to_have_text(long)
    page.keyboard.press('Escape')
    page.get_by_role('button', name='Enlarge image').last.click()
    expect(page.get_by_role('dialog', name='Image preview')).to_be_visible()


def test_platform_cli_session_opens_one_database_and_expires(page_sqlite):
    page = page_sqlite
    entry = urlparse(page.url)._replace(path="/quarry/", query="", fragment="").geturl()
    session = "/quarry/session/" + "a" * 32 + "/"
    calls = []

    def hosted(route):
        request = route.request
        path = urlparse(request.url).path
        if request.resource_type == "document":
            response = route.fetch(url=entry)
            route.fulfill(response=response, body=response.text().replace(
                "<head>", '<head><meta name="quarry-mode" content="platform">'
                '<meta name="quarry-cli-session" content="true">', 1))
        elif path == "/quarry/browser-ticket/consume":
            calls.append(request.post_data_json)
            route.fulfill(json={"path": session})
        elif path == session + "api/platform":
            assert "authorization" not in request.headers
            route.fulfill(headers={"x-quarry-session-remaining-ms": "2500"}, json={
                "mode": "hosted", "principal": {"id": "dev-user"}, "capabilities": {},
                "resources": [{"id": "only", "project": "brain", "db": "one-db", "env": "dev",
                               "engine": "sqlite", "production": True}],
            })
        elif path.startswith(session + "api/"):
            route.fulfill(json={"tables": [], "groups": [], "workspaces": [], "engine": "sqlite"})
        else:
            route.continue_()

    page.route("**/quarry/**", hosted)
    page.goto(entry, wait_until="domcontentloaded")
    page.get_by_text("Open the database again with bcli.", exact=True).wait_for()
    assert page.locator("#sql").count() == 0
    page.goto(entry + "?launch=1#quarry_handoff=one-use", wait_until="domcontentloaded")
    page.wait_for_url("**" + session)
    page.locator("#sql").wait_for()
    assert urlparse(page.url).path == session
    assert page.locator("#linkBtn").count() == 0
    assert page.evaluate("async () => (await fetch(location.pathname + 'api/platform')).ok")
    assert calls == [{"code": "one-use"}]
    assert not page.evaluate("location.hash")
    page.get_by_text("Open the database again with bcli.", exact=True).wait_for()
    assert page.locator("#sql").count() == 0


def test_copy_cli_exec_command_copies_quoted_command(page_clip):
    page = page_clip
    _select_testpg(page)
    sql = "select 'it''s ok' as note from customers limit 5"
    _set_sql(page, sql)
    page.locator("#copyCliBtn").click()
    page.wait_for_selector("#toast", state="visible")
    copied = page.evaluate("navigator.clipboard.readText()")
    assert copied.startswith("qy ")
    assert "exec 'testpg'" in copied
    assert "--env 'test'" in copied
    assert "--sql " in copied


def test_cmd_k_tab_search_switches_across_databases(page):
    _select_testpg(page)
    page.evaluate(
        """() => {
            const now = Date.now();
            localStorage.setItem("qy_tabs", JSON.stringify([
              { id: "t1", db: "testpg", env: "test", sql: "select 'from_group_a' as marker", visited: now },
              { id: "t2", db: "other_db", env: "dev", sql: "select 'from_group_b' as marker", visited: now - 1000 }
            ]));
            localStorage.setItem("qy_ati", "0");
            localStorage.removeItem("qy_tabres");
        }"""
    )
    page.reload()
    page.wait_for_selector("#tabs .tab")
    assert page.locator("#tabs .tab").count() == 1

    # Open tab search with Cmd/Ctrl+K and switch to All DBs scope to find the other group's tab.
    page.keyboard.press("Control+k")
    menu = page.locator("details.tab-menu")
    assert menu.evaluate("el => el.open") is True
    page.locator("#tabScopeAll").click()
    menu.locator("input").fill("from_group_b")
    menu.locator(".tab-menu-items button").first.click()
    page.wait_for_timeout(150)
    assert "from_group_b" in page.locator("#sql").input_value()


def test_close_stale_tabs_preserves_sql_in_history(page):
    _select_testpg(page)
    old_ts = 1_000_000  # well over 7 days ago
    page.evaluate(
        """([oldTs]) => {
            const now = Date.now();
            localStorage.setItem("qy_tabs", JSON.stringify([
              { id: "t1", db: "testpg", env: "test", sql: "select 'active_tab'", visited: 2, lastActiveAt: now },
              { id: "t2", db: "testpg", env: "test", sql: "select 'stale_tab_sql'", visited: 1, lastActiveAt: oldTs }
            ]));
            localStorage.setItem("qy_ati", "0");
            localStorage.removeItem("qy_tabres");
        }""",
        [old_ts],
    )
    page.reload()
    page.wait_for_selector("#tabs .tab")
    # Create a real fresh tab via UI and switch back to t1 so fresh tab must NOT be classified as stale.
    page.locator("#tabAdd").click()
    _set_sql(page, "select 'fresh_tab_sql'")
    page.locator('#tabs .tab[data-i="0"]').click()
    assert page.locator("#tabs .tab").count() == 3

    page.locator("#tabList").click()
    page.locator("#closeStaleTabs").click()
    page.wait_for_timeout(150)
    assert page.locator("#tabs .tab").count() == 2
    assert "active_tab" in page.locator("#sql").input_value()
    # UX invariant: closing stale tab preserves its SQL in history.
    hist = page.evaluate("localStorage.getItem('qy_hist') || ''")
    assert "stale_tab_sql" in hist
