#!/usr/bin/env python3
"""Check Quarry's bilingual presentation links and images without network access."""
from functools import lru_cache
from html.parser import HTMLParser
from pathlib import Path
import re
import sys
from urllib.parse import unquote, urljoin, urlsplit

PAGES = "https://yiminspace.github.io/quarry/"
ENTRIES = ("README.md", "README.zh-CN.md", "site/index.html", "site/zh.html", "docs/install.md")


class Markup(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []
        self.anchors = set()

    def handle_starttag(self, tag, attributes):
        attrs = dict(attributes)
        if attrs.get("id"):
            self.anchors.add(attrs["id"])
        if tag == "a" and attrs.get("name"):
            self.anchors.add(attrs["name"])
        for name in ("href", "src", "data-dark", "data-light"):
            if attrs.get(name):
                self.links.append(attrs[name])
        if attrs.get("srcset") and not attrs["srcset"].startswith("data:"):
            self.links.extend(item.split()[0] for item in attrs["srcset"].split(",") if item.strip())
        if tag == "meta" and (attrs.get("property") or attrs.get("name")) in (
            "og:image", "twitter:image", "og:url",
        ):
            if attrs.get("content"):
                self.links.append(attrs["content"])
        # The standalone workbench preview can switch images in an inline handler.
        self.links.extend(re.findall(r"""['"](assets/[^'"]+)['"]""", attrs.get("onclick") or ""))


def document(path):
    text = path.read_text(encoding="utf-8")
    result = Markup()
    # Installer commands contain a published Pages URL even inside a code sample.
    for url in re.findall(r"\bcurl\s+-\w+\s+(" + re.escape(PAGES) + r"""[^\s'"<>`]+)""", text):
        result.links.append(url)
    if path.suffix == ".md":
        # Only inline Markdown destinations and ATX headings used by these pages.
        prose = []
        fence = ""
        for line in text.splitlines():
            marker = re.match(r"^ {0,3}(`{3,}|~{3,})", line)
            if marker and not fence:
                fence = marker[1]
            elif fence:
                if line.strip().startswith(fence) and not line.strip().strip(fence[0]):
                    fence = ""
            else:
                if heading := re.match(r"^#{1,6}\s+(.+?)\s*#*\s*$", line):
                    slug = re.sub(r"[^\w -]", "", heading[1].lower()).replace(" ", "-")
                    result.anchors.add(slug)
                prose.append(re.sub(r"(`+).*?\1", "", line))
        text = "\n".join(prose)
        # Match ]( rather than the label to include the outer link of image badges.
        for link in re.finditer(r"\]\(\s*(?:<([^>\n]+)>|([^\s)]+))", text):
            result.links.append(link[1] or link[2])
    result.feed(text)
    result.close()
    return result


def local_target(root, source, link):
    """Resolve links as GitHub or Pages would. Ignore other remote services."""
    site = root / "site"
    if source.is_relative_to(site):
        link = urljoin(PAGES + source.relative_to(site).as_posix(), link)
    url = urlsplit(link)
    path = unquote(url.path)
    if url.hostname == "yiminspace.github.io" and (path == "/quarry" or path.startswith("/quarry/")):
        relative = path.removeprefix("/quarry").lstrip("/")
        target = root / "install.sh" if relative == "install.sh" else site / relative
        if target.is_dir():
            target /= "index.html"
    elif url.hostname == "github.com":
        if match := re.fullmatch(r"/yiminspace/quarry/(?:blob|tree)/main/(.+)", path):
            target = root / match[1]
        elif match := re.fullmatch(r"/yiminspace/quarry/actions/workflows/([^/]+)(?:/badge\.svg)?", path):
            target = root / ".github/workflows" / match[1]
        else:
            return None
    elif url.scheme or url.netloc:
        return None
    elif path:
        target = root / path.lstrip("/") if path.startswith("/") else source.parent / path
    else:
        target = source
    return target.resolve(), unquote(url.fragment)


def check(root):
    root = root.resolve()
    problems = []
    read = lru_cache(maxsize=None)(document)
    for entry in ENTRIES:
        source = root / entry
        if not source.is_file():
            problems.append(f"{entry}: missing document")
            continue
        for link in sorted(set(read(source).links)):
            destination = local_target(root, source, link)
            if destination is None:
                continue
            target, fragment = destination
            if not target.is_relative_to(root) or not target.exists():
                problems.append(f"{entry}: missing target for {link}")
            elif fragment and target.suffix in (".html", ".md") and target.is_file():
                if fragment not in read(target).anchors:
                    problems.append(f"{entry}: missing anchor for {link}")
    return problems


if __name__ == "__main__":
    errors = check(Path(__file__).resolve().parents[1])
    if errors:
        print("\n".join(errors), file=sys.stderr)
        sys.exit(1)
    print("Quarry presentation links and assets checked.")
