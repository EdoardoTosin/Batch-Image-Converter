#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "markdown-it-py>=4",
#     "mdit-py-plugins>=0.5",
#     "pygments>=2.19",
# ]
#
# [tool.uv]
# exclude-newer = "7 days"
# ///
"""
Update the article in docs/index.html from README.md; the rest of the page is kept.

Usage (from project root):
    uv run tools/docs.py
"""
from __future__ import annotations

import re
from pathlib import Path

from markdown_it import MarkdownIt
from mdit_py_plugins.anchors import anchors_plugin
from pygments import highlight
from pygments.formatters import HtmlFormatter
from pygments.lexers import get_lexer_by_name
from pygments.util import ClassNotFound

ROOT = Path(__file__).resolve().parent.parent
PAGE = ROOT / "docs" / "index.html"
ARTICLE = re.compile(r'(<article class="markdown-body">).*(</article>)', re.DOTALL)


def _highlight(code: str, lang: str, _attrs: str) -> str:
    """Highlight a fenced block; an empty result keeps the plain rendering."""
    try:
        lexer = get_lexer_by_name(lang)
    except ClassNotFound:
        return ""
    body = highlight(code, lexer, HtmlFormatter(nowrap=True))
    return f'<pre class="highlight"><code>{body}</code></pre>\n'


def main() -> None:
    markdown = MarkdownIt("gfm-like", {"linkify": False, "highlight": _highlight})
    markdown.use(
        anchors_plugin, max_level=6, permalink=True, permalinkBefore=True, permalinkSymbol=""
    )
    body = markdown.render((ROOT / "README.md").read_text(encoding="utf-8"))
    body = body.replace('class="header-anchor"', 'class="header-link"')

    page, found = ARTICLE.subn(
        lambda m: f"{m[1]}\n{body}{m[2]}", PAGE.read_text(encoding="utf-8")
    )
    if found != 1:
        raise RuntimeError('<article class="markdown-body"> not found in docs/index.html')
    PAGE.write_text(page, encoding="utf-8", newline="\n")
    print(f"Updated: {PAGE}")


if __name__ == "__main__":
    main()
