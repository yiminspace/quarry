#!/usr/bin/env python3
"""Choose CI checks for a verified Git change against a successful main commit."""
from collections.abc import Callable, Mapping
from datetime import date
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import subprocess
import tomllib
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

ROOT_DOCS = frozenset({
    "AGENTS.md", "ARCHITECTURE.zh-CN.md", "CLAUDE.md", "CODE_OF_CONDUCT.md",
    "COMPATIBILITY.md", "CONTRIBUTING.md", "README.md", "README.zh-CN.md",
    "SECURITY.md", "TESTING.md",
})
SITE_ASSETS = frozenset({
    ".css", ".gif", ".html", ".ico", ".jpeg", ".jpg", ".js", ".png", ".svg",
    ".webp", ".woff", ".woff2",
})
WEB_CONFIG = frozenset({
    "web/eslint.config.js", "web/index.html", "web/package-lock.json", "web/package.json",
    "web/scripts/check-invariants.mjs", "web/scripts/check-invariants.test.mjs",
    "web/tsconfig.json", "web/tsconfig.node.json", "web/vite.config.ts",
})
BROWSER_TESTS = frozenset({
    "tests/test_gui_browser.py", "tests/test_gui_browser_features.py",
    "tests/test_gui_react_app.py", "tests/test_gui_visual.py",
})
CARGO_FILES = frozenset({"Cargo.toml", "Cargo.lock"})
WORKSPACE_PACKAGES = frozenset({
    "quarry-assistant", "quarry-cli", "quarry-core", "quarry-local",
    "quarry-platform", "quarry-runtime", "quarry-server", "quarry-service",
})
CHANGELOG = "CHANGELOG.md"
UNRELEASED = b"\n## [Unreleased]\n\n"


def git(root: Path, *arguments: str) -> bytes:
    return subprocess.check_output(
        ["git", *arguments], cwd=root, stderr=subprocess.PIPE, timeout=15,
    )


def commit_id(value: object) -> bool:
    return isinstance(value, str) and value != "0" * 40 and bool(re.fullmatch(r"[0-9a-f]{40}", value))


def verified_range(
    root: Path, environment: Mapping[str, str], event: object,
) -> tuple[str, str] | None:
    workflow = environment.get("GITHUB_WORKFLOW_REF")
    if (
        not isinstance(event, dict)
        or not workflow
        or workflow != environment.get("CI_JOB_WORKFLOW_REF")
        or environment.get("CI_CHECKOUT_REF")
    ):
        return None

    event_name = environment.get("GITHUB_EVENT_NAME")
    if event_name not in {"push", "pull_request"}:
        return None

    head = environment.get("GITHUB_SHA")
    if not commit_id(head) or git(root, "rev-parse", "HEAD").decode().strip() != head:
        return None

    if event_name == "push":
        if (
            environment.get("GITHUB_REF") != "refs/heads/main"
            or event.get("ref") != "refs/heads/main"
            or event.get("after") != head
            or event.get("forced") is not False
        ):
            return None
        base = event.get("before")
    else:
        pull = event["pull_request"]
        if (
            pull["base"]["ref"] != "main"
            or environment.get("GITHUB_REF") != f"refs/pull/{event['number']}/merge"
        ):
            return None
        base, branch_head = pull["base"]["sha"], pull["head"]["sha"]
        parents = git(root, "rev-list", "--parents", "-n", "1", head).decode().split()
        if parents != [head, base, branch_head]:
            return None

    if not commit_id(base) or base == head:
        return None
    git(root, "merge-base", "--is-ancestor", base, head)
    return base, head


def changed_files(root: Path, base: str, head: str) -> set[str] | None:
    raw = git(root, "diff", "--raw", "-z", "--no-renames", "--no-ext-diff", base, head, "--")
    if not raw or not raw.endswith(b"\0"):
        return None
    entries = raw[:-1].split(b"\0")
    if len(entries) % 2:
        return None
    files = set()
    for metadata, path in zip(entries[::2], entries[1::2]):
        old_mode, new_mode, _, _, status = metadata.split()
        if (
            status not in {b"A", b"D", b"M"}
            or old_mode not in {b":000000", b":100644"}
            or new_mode not in {b"000000", b"100644"}
        ):
            return None
        files.add(path.decode())
    return files


def is_document(path: str) -> bool:
    return path in ROOT_DOCS or (path.startswith("docs/") and path.endswith(".md"))


def is_presentation(path: str) -> bool:
    return is_document(path) or (path.startswith("site/") and Path(path).suffix in SITE_ASSETS)


def is_frontend(path: str) -> bool:
    return (
        path in WEB_CONFIG or path in BROWSER_TESTS
        or path.startswith(("web/src/", "web/public/", "web/dist/"))
    )


def unreleased_notes_only(root: Path, base: str, head: str) -> bool:
    def surrounding_sections(commit: str) -> tuple[str, str]:
        # The embedded Rust changelog parser starts or ends a release at a line beginning "## ".
        # Require the first such heading to be canonical and compare all bytes outside its notes.
        text = git(root, "show", f"{commit}:{CHANGELOG}").decode("utf-8")
        prefix, marker, remainder = text.partition(UNRELEASED.decode())
        if not marker or re.search(r"^## ", prefix, re.MULTILINE):
            raise ValueError("missing initial Unreleased section")
        following = re.search(r"^## ", remainder, re.MULTILINE)
        return prefix, remainder[following.start():] if following else ""

    return surrounding_sections(base) == surrounding_sections(head)


def version_order(version: str) -> tuple[int, int, int, bool, int]:
    match = re.fullmatch(r"(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-rc\.([1-9]\d*))?", version)
    if not match:
        raise ValueError("unsupported version")
    major, minor, patch, candidate = match.groups()
    return int(major), int(minor), int(patch), candidate is None, int(candidate or 0)


def exact_changelog_stamp(before: bytes, after: bytes, version: str) -> bool:
    start, marker, suffix = before.partition(UNRELEASED)
    prefix = start + marker
    if not marker or not (after.startswith(prefix) and after.endswith(suffix)):
        return False
    heading = after[len(prefix):len(after) - len(suffix)]
    match = re.fullmatch(
        rb"## \[" + re.escape(version.encode()) + rb"\] - (\d{4}-\d{2}-\d{2})\n\n",
        heading,
    )
    if not match:
        return False
    date.fromisoformat(match[1].decode())
    return True


def version_only(root: Path, base: str, head: str, stamp_changelog: bool) -> bool:
    def contents(commit: str, path: str) -> bytes:
        return git(root, "show", f"{commit}:{path}")

    old_manifest = contents(base, "Cargo.toml")
    new_manifest = contents(head, "Cargo.toml")
    old_version = tomllib.loads(old_manifest.decode())["workspace"]["package"]["version"]
    new_version = tomllib.loads(new_manifest.decode())["workspace"]["package"]["version"]
    if version_order(new_version) <= version_order(old_version):
        return False
    old_line = f'[workspace.package]\nversion = "{old_version}"\n'.encode()
    new_line = f'[workspace.package]\nversion = "{new_version}"\n'.encode()
    if old_manifest.count(old_line) != 1 or old_manifest.replace(old_line, new_line) != new_manifest:
        return False

    lock = contents(base, "Cargo.lock")
    workspace_packages = [package for package in tomllib.loads(lock.decode())["package"] if "source" not in package]
    if (
        len(workspace_packages) != len(WORKSPACE_PACKAGES)
        or {package["name"] for package in workspace_packages} != WORKSPACE_PACKAGES
        or any(package["version"] != old_version for package in workspace_packages)
    ):
        return False
    for package in workspace_packages:
        stanza = f'\n[[package]]\nname = "{package["name"]}"\nversion = "'.encode()
        old_line, new_line = [stanza + f'{version}"\n'.encode() for version in (old_version, new_version)]
        if lock.count(old_line) != 1:
            return False
        lock = lock.replace(old_line, new_line)
    if lock != contents(head, "Cargo.lock"):
        return False

    return not stamp_changelog or exact_changelog_stamp(
        contents(base, CHANGELOG), contents(head, CHANGELOG), new_version,
    )


def green_main_predecessor(repository: str, commit: str) -> bool:
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
        return False
    query = urlencode({"branch": "main", "event": "push", "head_sha": commit, "per_page": 1})
    url = f"https://api.github.com/repos/{repository}/actions/workflows/ci.yml/runs?{query}"
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2026-03-10"}
    request = Request(url, headers=headers)
    if token := os.environ.get("CI_ACTIONS_TOKEN"):
        # Scope the token to this request on api.github.com.
        request.add_unredirected_header("Authorization", f"Bearer {token}")
    try:
        response = urlopen(request, timeout=10)
    except HTTPError as error:
        if not token or error.code not in {401, 403}:
            raise
        # Public runs are also readable when the caller's token lacks Actions access.
        error.close()
        response = urlopen(Request(url, headers=headers), timeout=10)
    with response:
        result = json.load(response)
    match result:
        case {"workflow_runs": [{"head_sha": sha, "head_branch": "main", "event": "push",
                                  "status": "completed", "conclusion": "success"}]}:
            return sha == commit
    return False


def ci_scope(
    root: Path,
    environment: Mapping[str, str],
    event: object,
    predecessor_green: Callable[[str, str], bool] = green_main_predecessor,
) -> tuple[str, str]:
    try:
        revisions = verified_range(root, environment, event)
        if revisions is None:
            return "full", "no verified direct Git change range"
        base, head = revisions

        files = changed_files(root, base, head)
        if not files:
            return "full", "no supported changed files"
        if "docs/install.md" in files:
            # Every native archive ships this file.
            git(root, "cat-file", "-e", f"{head}:docs/install.md")
        if (
            CARGO_FILES <= files
            and all(is_document(path) for path in files - CARGO_FILES - {CHANGELOG})
            and version_only(root, base, head, CHANGELOG in files)
        ):
            profile, reason = "version", "Cargo version stamp only"
        else:
            if CHANGELOG in files and not unreleased_notes_only(root, base, head):
                return "full", "changelog changes outside the initial Unreleased notes"
            remaining = {path for path in files - {CHANGELOG} if not is_presentation(path)}
            if not remaining:
                profile, reason = "presentation", "documentation or static site change"
            elif all(is_frontend(path) for path in remaining):
                profile, reason = "frontend", "browser workbench change"
            else:
                return "full", "runtime, infrastructure, or unrecognized changes"

        # Only inherit coverage from a successful direct main run on this exact base.
        if not predecessor_green(environment["GITHUB_REPOSITORY"], base):
            return "full", "main base has no successful CI"
        return profile, reason
    except (HTTPException, KeyError, OSError, TypeError, ValueError, subprocess.SubprocessError):
        return "full", "change scope or predecessor could not be verified"


def main() -> None:
    try:
        event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
    except (KeyError, OSError, ValueError):
        event = {}
    profile, reason = ci_scope(Path.cwd(), os.environ, event)
    print(f"CI profile: {profile} ({reason})")
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as output:
        print(f"profile={profile}", file=output)


if __name__ == "__main__":
    main()
