"""Coverage decisions from real Git snapshots without an Actions runner."""
from io import BytesIO
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit
from urllib.request import HTTPRedirectHandler

from scripts import ci_scope as scope


class CIScopeTest(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.git("init", "-b", "main")
        self.manifest = '[workspace.package]\nversion = "2.0.1"\nedition = "2024"\n'
        self.lock = 'version = 4\n' + ''.join(
            f'\n[[package]]\nname = "{name}"\nversion = "2.0.1"\n'
            for name in sorted(scope.WORKSPACE_PACKAGES)
        ) + '\n[[package]]\nname = "dependency"\nversion = "2.0.1"\nsource = "registry+test"\n'
        self.changelog = '# Changelog\n\n## [Unreleased]\n\n- Existing notes.\n\n## [Unreleased]\n\n- Historical entry.\n'
        self.write("Cargo.toml", self.manifest)
        self.write("Cargo.lock", self.lock)
        self.write("CHANGELOG.md", self.changelog)
        self.write("README.md", "Original docs.\n")
        self.write("docs/install.md", "Archive install instructions.\n")
        self.write("apps/qy/src/example.rs", "fn example() {}\n")
        self.base = self.commit()
        self.workflow = "yiminspace/quarry/.github/workflows/ci.yml@refs/heads/main"
        self.green = lambda repository, base: (repository, base) == ("yiminspace/quarry", self.base)

    def git(self, *args):
        return subprocess.check_output(
            ["git", "-c", "user.name=CI Fixture", "-c", "user.email=fixture@example.test",
             "-c", "commit.gpgSign=false", *args],
            cwd=self.root, stderr=subprocess.PIPE, text=True,
        ).strip()

    def write(self, path, content):
        path = self.root / path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)

    def commit(self):
        self.git("add", "-A")
        self.git("commit", "--allow-empty", "-m", "fixture")
        return self.git("rev-parse", "HEAD")

    def push(self, head):
        env = {
            "GITHUB_EVENT_NAME": "push", "GITHUB_SHA": head, "GITHUB_REF": "refs/heads/main",
            "GITHUB_REPOSITORY": "yiminspace/quarry", "GITHUB_WORKFLOW_REF": self.workflow,
            "CI_JOB_WORKFLOW_REF": self.workflow,
        }
        return env, {"before": self.base, "after": head, "ref": env["GITHUB_REF"], "forced": False}

    def write_version_stamp(self):
        self.write("Cargo.toml", self.manifest.replace('"2.0.1"', '"2.1.0"'))
        self.write("Cargo.lock", self.lock.replace('version = "2.0.1"', 'version = "2.1.0"', 8))
        self.write("CHANGELOG.md", self.changelog.replace("- Existing", "## [2.1.0] - 2026-11-06\n\n- Existing"))

    def profile(self, head=None, predecessor=None):
        env, event = self.push(head or self.commit())
        return scope.ci_scope(self.root, env, event, predecessor or self.green)[0]

    def test_documentation_only_reuses_green_base(self):
        self.write("README.md", "Updated docs.\n")
        self.write("docs/guides/start.md", "A new guide.\n")
        self.assertEqual(self.profile(), "presentation")

    def test_readmes_site_assets_and_unreleased_notes_share_presentation_checks(self):
        self.write("README.zh-CN.md", "快速入门\n")
        self.write("site/index.html", '<img src="assets/gui.png">')
        self.write("site/assets/gui.png", "image fixture")
        notes = self.changelog.replace("- Existing notes.", "- 新增入门示例。\n- Existing notes.")
        self.write("CHANGELOG.md", notes)
        self.assertEqual(self.profile(), "presentation")

    def test_unreleased_notes_with_changed_release_or_invalid_text_require_full_ci(self):
        original = self.changelog
        cases = {
            "new release": original.replace("- Existing", "## v1.8.0 (2026-07-12)\n\n- Existing"),
            "section boundary": original.replace("- Existing", "## Other section\n\n- Existing"),
            "header edit": original.replace("# Changelog", "# Changes"),
            "reordered header": "## Preamble\n" + original,
            "historical Unreleased": original.replace("- Historical", "- Updated historical"),
            "invalid utf8": original.encode().replace(b"Existing notes.", b"\xff"),
        }
        for label, content in cases.items():
            with self.subTest(label=label):
                self.git("reset", "--hard", self.base)
                (self.root / "CHANGELOG.md").write_bytes(
                    content.encode() if isinstance(content, str) else content
                )
                self.assertEqual(self.profile(), "full")

    def test_frontend_checks_cover_sources_dist_and_browser_suites(self):
        self.write("README.md", "Updated workbench guide.\n")
        self.write("site/zh.html", "浏览器工作台")
        self.write("CHANGELOG.md", self.changelog.replace("Existing notes.", "New workbench."))
        self.write("web/src/Grid.tsx", "export const Grid = () => null;")
        self.write("web/package-lock.json", "{}")
        self.write("src/quarry/web_dist/assets/grid.js", "export const grid = null;")
        self.write("tests/test_gui_browser_features.py", "# browser checks\n")
        self.assertEqual(self.profile(), "frontend")
        self.write("crates/quarry-core/src/lib.rs", "pub mod queries;")
        self.assertEqual(self.profile(), "full")

    def test_standalone_frontend_inputs_select_frontend_checks(self):
        for path in ("web/src/App.tsx", "web/package.json", "web/vite.config.ts", "web/public/favicon.svg",
                     "src/quarry/web_dist/index.html", *sorted(scope.BROWSER_TESTS)):
            with self.subTest(path=path):
                self.git("reset", "--hard", self.base)
                self.write(path, "changed\n")
                self.assertEqual(self.profile(), "frontend")

    def test_renames_and_mode_changes_cannot_hide_full_ci_inputs(self):
        self.git("mv", "apps/qy/src/example.rs", "README.zh-CN.md")
        self.assertEqual(self.profile(), "full")
        self.git("reset", "--hard", self.base)
        self.git("mv", "docs/install.md", "docs/setup.md")
        self.assertEqual(self.profile(), "full")
        self.git("reset", "--hard", self.base)
        self.write("site/preview.js", "example\n")
        (self.root / "site/preview.js").chmod(0o755)
        self.assertEqual(self.profile(), "full")

    def test_version_stamp_reuses_green_base(self):
        self.write_version_stamp()
        self.write("docs/release-notes.md", "Release docs.\n")
        self.assertEqual(self.profile(), "version")

    def test_historical_changelog_or_invalid_version_stamp_requires_full_ci(self):
        self.write("CHANGELOG.md", self.changelog + "- Added release notes.\n")
        self.assertEqual(self.profile(), "full")
        self.git("reset", "--hard", self.base)
        self.write_version_stamp()
        with (self.root / "CHANGELOG.md").open("a") as changelog:
            changelog.write("- Also changed content.\n")
        self.assertEqual(self.profile(), "full")
        self.git("reset", "--hard", self.base)
        self.write_version_stamp()
        self.write("CHANGELOG.md", self.changelog.replace("- Historical", "## [2.1.0] - 2026-11-06\n\n- Historical"))
        self.assertEqual(self.profile(), "full")

    def test_other_cargo_edits_require_full_ci(self):
        self.write("Cargo.toml", self.manifest.replace('"2.0.1"', '"2.1.0"'))
        self.assertEqual(self.profile(), "full")
        self.git("reset", "--hard", self.base)
        self.write_version_stamp()
        self.write("Cargo.lock", (self.root / "Cargo.lock").read_text().replace('source = "registry+test"', 'source = "registry+other"'))
        self.assertEqual(self.profile(), "full")

    def test_runtime_tests_unknown_paths_and_symlink_require_full_ci(self):
        for path in ("apps/qy/src/example.rs", "tests/test_new.py", "docs/new.html",
                     "site/install.sh", "install.sh", ".github/workflows/ci.yml", "web/unknown", "tests/conftest.py"):
            with self.subTest(path=path):
                self.git("reset", "--hard", self.base)
                self.write(path, "changed\n")
                self.assertEqual(self.profile(), "full")
        self.git("reset", "--hard", self.base)
        (self.root / "README.md").unlink()
        (self.root / "README.md").symlink_to("apps/qy/src/example.rs")
        self.assertEqual(self.profile(), "full")

    def test_absent_or_unavailable_base_ci_requires_full_ci(self):
        self.write("README.md", "Changed docs.\n")
        head = self.commit()
        self.assertEqual(self.profile(head, lambda *_: False), "full")

        def unavailable(*_):
            raise subprocess.TimeoutExpired("gh", 15)

        self.assertEqual(self.profile(head, unavailable), "full")

    def test_only_exact_green_actions_run_counts(self):
        exact = {"head_sha": self.base, "head_branch": "main", "event": "push",
                 "status": "completed", "conclusion": "success"}
        with patch.dict(os.environ, CI_ACTIONS_TOKEN=""), patch.object(
            scope, "urlopen", return_value=BytesIO(json.dumps({"workflow_runs": [exact]}).encode())
        ) as rest:
            self.assertTrue(scope.green_main_predecessor("yiminspace/quarry", self.base))
            request = rest.call_args.args[0]
            self.assertIsNone(request.get_header("Authorization"))
            url = urlsplit(request.full_url)
            self.assertEqual(url.netloc, "api.github.com")
            self.assertEqual(url.path, "/repos/yiminspace/quarry/actions/workflows/ci.yml/runs")
            self.assertEqual(parse_qs(url.query), {
                "branch": ["main"], "event": ["push"], "head_sha": [self.base], "per_page": ["1"],
            })
        for result in ([], [dict(exact, status="queued")], [dict(exact, conclusion="failure")],
                       [dict(exact, head_sha="1" * 40)], [dict(exact, event="workflow_dispatch")],
                       [dict(exact, head_branch="feature")]):
            response = BytesIO(json.dumps({"workflow_runs": result}).encode())
            with self.subTest(result=result), patch.object(scope, "urlopen", return_value=response):
                self.assertFalse(scope.green_main_predecessor("yiminspace/quarry", self.base))

    def test_actions_token_is_scoped_to_eligible_github_api_lookup(self):
        self.write("README.md", "Changed docs.\n")
        head = self.commit()
        result = {"workflow_runs": [{"head_sha": self.base, "head_branch": "main", "event": "push",
                                     "status": "completed", "conclusion": "success"}]}
        with patch.dict(os.environ, CI_ACTIONS_TOKEN="fixture-token"), patch.object(
            scope, "urlopen", return_value=BytesIO(json.dumps(result).encode())
        ) as rest:
            self.assertEqual(self.profile(head, scope.green_main_predecessor), "presentation")
            request = rest.call_args.args[0]
            self.assertEqual(urlsplit(request.full_url).netloc, "api.github.com")
            self.assertEqual(request.get_header("Authorization"), "Bearer fixture-token")
            redirected = HTTPRedirectHandler().redirect_request(
                request, None, 302, "Found", {}, "https://example.test/redirect"
            )
            self.assertIsNone(redirected.get_header("Authorization"))

            rest.reset_mock()
            self.write(".github/workflows/ci.yml", "name: CI\n")
            self.assertEqual(self.profile(self.commit(), scope.green_main_predecessor), "full")
            rest.assert_not_called()

    def test_limited_token_retries_public_lookup_once_on_auth_errors(self):
        self.write("README.md", "Changed docs.\n")
        head = self.commit()
        result = {"workflow_runs": [{"head_sha": self.base, "head_branch": "main", "event": "push",
                                     "status": "completed", "conclusion": "success"}]}
        for status in (401, 403):
            with self.subTest(status=status), patch.dict(os.environ, CI_ACTIONS_TOKEN="fixture-token"):
                rejected = HTTPError("https://api.github.com", status, "Denied", None, None)
                public_result = BytesIO(json.dumps(result).encode())
                with patch.object(scope, "urlopen", side_effect=[rejected, public_result]) as rest:
                    self.assertEqual(self.profile(head, scope.green_main_predecessor), "presentation")
                    authenticated, public = [call.args[0] for call in rest.call_args_list]
                    self.assertEqual(authenticated.full_url, public.full_url)
                    self.assertIsNotNone(authenticated.get_header("Authorization"))
                    self.assertIsNone(public.get_header("Authorization"))
                with patch.object(scope, "urlopen", side_effect=[rejected, URLError("Unavailable")]) as rest:
                    self.assertEqual(self.profile(head, scope.green_main_predecessor), "full")
                    self.assertEqual(rest.call_count, 2)
        with patch.dict(os.environ, CI_ACTIONS_TOKEN="fixture-token"), patch.object(
            scope, "urlopen", side_effect=HTTPError("https://api.github.com", 503, "Unavailable", None, None)
        ) as rest:
            self.assertEqual(self.profile(head, scope.green_main_predecessor), "full")
            rest.assert_called_once()

    def test_public_api_errors_require_full_ci(self):
        self.write("README.md", "Changed docs.\n")
        head = self.commit()
        for error in (HTTPError("https://api.github.com", 403, "Forbidden", None, None),
                      HTTPError("https://api.github.com", 429, "Too Many Requests", None, None),
                      URLError("Unavailable")):
            with self.subTest(error=error), patch.dict(os.environ, CI_ACTIONS_TOKEN=""), patch.object(
                scope, "urlopen", side_effect=error
            ) as rest:
                self.assertEqual(self.profile(head, scope.green_main_predecessor), "full")
                rest.assert_called_once()

    def test_unknown_push_checkout_and_reusable_or_manual_workflow_require_full_ci(self):
        self.write("README.md", "Changed docs.\n")
        env, event = self.push(self.commit())
        for changed_env, changed_event in (
            (dict(env, GITHUB_EVENT_NAME="workflow_dispatch"), event),
            (dict(env, GITHUB_EVENT_NAME="workflow_call"), event),
            (dict(env, CI_JOB_WORKFLOW_REF="other caller"), event),
            (dict(env, CI_JOB_WORKFLOW_REF=""), event),
            (dict(env, CI_CHECKOUT_REF=self.base), event),
            (dict(env, GITHUB_SHA=self.base), event),
            (env, dict(event, before="0" * 40)),
            (env, dict(event, forced=True)),
            (env, []),
        ):
            with self.subTest(env=changed_env, event=changed_event):
                with patch.object(scope, "urlopen") as rest:
                    self.assertEqual(scope.ci_scope(self.root, changed_env, changed_event)[0], "full")
                    rest.assert_not_called()

    def test_pull_request_uses_verified_merge_commit_and_green_main_base(self):
        self.git("checkout", "-b", "feature")
        self.write("README.md", "Changed docs.\n")
        branch_head = self.commit()
        self.git("checkout", "main")
        self.git("merge", "--no-ff", "-m", "synthetic merge", "feature")
        env, _ = self.push(self.git("rev-parse", "HEAD"))
        env.update(GITHUB_EVENT_NAME="pull_request", GITHUB_REF="refs/pull/7/merge")
        event = {"number": 7, "pull_request": {
            "base": {"sha": self.base, "ref": "main"}, "head": {"sha": branch_head},
        }}
        self.assertEqual(scope.ci_scope(self.root, env, event, self.green)[0], "presentation")
        self.assertEqual(scope.ci_scope(self.root, env, event, lambda *_: False)[0], "full")
        event["pull_request"]["head"]["sha"] = self.base
        self.assertEqual(scope.ci_scope(self.root, env, event, self.green)[0], "full")
