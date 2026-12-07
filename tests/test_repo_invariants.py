"""Executable repository hygiene, link, and cross-layer invariant checks."""
from pathlib import Path
import re
import subprocess
import unittest

from scripts.check_presentation import document, local_target

ROOT = Path(__file__).resolve().parents[1]


def _tracked_files() -> list[str]:
    out = subprocess.check_output(["git", "ls-files"], cwd=ROOT, text=True)
    return [line for line in out.splitlines() if line]


class RepoInvariantsTest(unittest.TestCase):
    def test_no_local_credentials_or_state_artifacts_tracked(self):
        violations = []
        for rel in _tracked_files():
            name = Path(rel).name
            in_fixtures = rel.startswith(("examples/", "tests/"))
            if name == "connections.toml" and not in_fixtures:
                violations.append(f"tracked connections.toml outside fixtures: {rel}")
            if name == "assistant-credentials.json":
                violations.append(f"tracked credential file: {rel}")
            if Path(rel).suffix in {".sqlite", ".sqlite3", ".db"} and not in_fixtures:
                violations.append(f"tracked local database artifact: {rel}")
        self.assertEqual(violations, [])

    def test_all_tracked_markdown_links_resolve(self):
        problems = []
        for rel in _tracked_files():
            if not rel.endswith(".md") or rel == "CHANGELOG.md":
                continue
            source = ROOT / rel
            if not source.is_file():
                continue
            for link in sorted(set(document(source).links)):
                destination = local_target(ROOT, source, link)
                if destination is None:
                    continue
                target, fragment = destination
                if not target.is_relative_to(ROOT) or not target.exists():
                    problems.append(f"{rel}: missing target for {link}")
                elif fragment and target.suffix in (".html", ".md") and target.is_file():
                    if fragment not in document(target).anchors:
                        problems.append(f"{rel}: missing anchor for {link}")
        self.assertEqual(problems, [])

    def test_pr_title_workflow_enforces_conventional_commits(self):
        workflow = (ROOT / ".github/workflows/pr-title.yml").read_text(encoding="utf-8")
        self.assertIn("amannn/action-semantic-pull-request", workflow)
        for commit_type in ("feat", "fix", "refactor", "chore", "docs"):
            self.assertRegex(workflow, rf"(?m)^\s+{commit_type}\s*$")

    def test_frontend_api_routes_exist_in_rust_backends(self):
        route_re = re.compile(r'["\'`](/api/[a-zA-Z0-9/_-]+)')
        backend_routes = set()
        for rel in (
            "apps/qy/src/http.rs",
            "apps/qy/src/gui_launch.rs",
            "apps/server/src/lib.rs",
            "crates/quarry-platform/src/lib.rs",
        ):
            prod = (ROOT / rel).read_text(encoding="utf-8").split("#[cfg(test)]")[0]
            backend_routes.update(r.rstrip("/") for r in route_re.findall(prod))

        external_or_prefix = {"/api/assistant", "/api/db", "/api/iam/auth/refresh"}
        frontend_routes = set()
        for path in (ROOT / "web/src").rglob("*"):
            if path.suffix in {".ts", ".tsx"} and ".test." not in path.name:
                text = path.read_text(encoding="utf-8")
                frontend_routes.update(r.rstrip("/") for r in route_re.findall(text))

        missing = sorted(frontend_routes - backend_routes - external_or_prefix)
        self.assertEqual(missing, [], f"Frontend calls undocumented/missing backend routes: {missing}")

    def test_ci_verifies_committed_web_dist_on_full_and_frontend_runs(self):
        ci = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
        self.assertIn("Verify the committed workbench matches the build", ci)
        self.assertNotIn("if: needs.scope.outputs.profile == 'frontend'\n        run: |\n          changes=$(git status --porcelain --untracked-files=all -- web/dist)", ci)


if __name__ == "__main__":
    unittest.main()
