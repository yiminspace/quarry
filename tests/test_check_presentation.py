import tempfile
import unittest
from pathlib import Path

from scripts.check_presentation import ENTRIES, PAGES, check


class PresentationTest(unittest.TestCase):
    def setUp(self):
        self.sandbox = tempfile.TemporaryDirectory()
        self.addCleanup(self.sandbox.cleanup)
        self.root = Path(self.sandbox.name)
        for entry in ENTRIES:
            self.write(entry)

    def write(self, entry, content=""):
        path = self.root / entry
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    def test_readme_badge_checks_workflow_and_linked_heading(self):
        self.write(".github/workflows/ci.yml")
        self.write("TESTING.md", "## GUI feature matrix\n")
        badge = "https://github.com/yiminspace/quarry/actions/workflows/ci.yml/badge.svg?branch=main"
        self.write("README.md", f"[![CI]({badge})](TESTING.md#gui-feature-matrix)")
        self.assertEqual(check(self.root), [])

        self.write("TESTING.md", "## GUI tests\n")
        (self.root / ".github/workflows/ci.yml").unlink()
        errors = check(self.root)
        self.assertIn("README.md: missing anchor for TESTING.md#gui-feature-matrix", errors)
        self.assertIn(f"README.md: missing target for {badge}", errors)

    def test_pictures_site_language_routes_and_social_image(self):
        for image in ("dark.png", "light.png", "light@2x.png", "card.png"):
            self.write(f"site/assets/{image}")
        self.write("README.zh-CN.md", '<picture>\n'
                   '<source srcset="site/assets/light.png 1x, site/assets/light@2x.png 2x">\n'
                   '<img src="site/assets/dark.png">\n</picture>\n'
                   f'[官网]({PAGES}zh.html)')
        self.write("site/index.html", f'<link rel="alternate" href="{PAGES}zh.html">')
        self.write("site/zh.html", f'<meta property="og:image" content="{PAGES}assets/card.png">'
                   f'<a href="{PAGES}">English</a><a href="#demo">演示</a>'
                   '<section id="demo"><img src="assets/dark.png?v=1"></section>')
        self.assertEqual(check(self.root), [])
        for image in ("light@2x.png", "card.png"):
            (self.root / "site/assets" / image).unlink()
        self.assertEqual(check(self.root), [
            "README.zh-CN.md: missing target for site/assets/light@2x.png",
            f"site/zh.html: missing target for {PAGES}assets/card.png",
        ])

    def test_quickstart_installer_and_external_links(self):
        url = "https://github.com/yiminspace/quarry/blob/main/README.md#quickstart"
        self.write("site/index.html", f'<a href="{url}">Start</a>')
        self.write("README.md", '<a id="quickstart"></a>\n'
                   '[releases](https://github.com/yiminspace/quarry/releases)\n'
                   '[external](https://example.org/network)\n'
                   '```sh\n[example](missing/placeholder)\n'
                   f'curl -fsSL {PAGES}install.sh | sh\n```')
        self.write("install.sh")
        self.assertEqual(check(self.root), [])
        self.write("README.md", f'curl -fsSL {PAGES}instal.sh | sh')
        self.assertEqual(check(self.root), [
            f"README.md: missing target for {PAGES}instal.sh",
            f"site/index.html: missing anchor for {url}",
        ])


if __name__ == "__main__":
    unittest.main()
