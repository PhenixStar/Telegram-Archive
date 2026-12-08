"""Shared helpers for tests that run real setup() code from the viewer template under node.

The viewer is one single-file Vue app. These helpers lift named functions or marked blocks
out of ``src/web/templates/index.html`` and run them in node with a test-supplied prelude
that stubs Vue (``ref``/``computed``/``watch``) and the browser objects the code touches.
Not a test module itself: test files import it.
"""

import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

INDEX_HTML = Path(__file__).resolve().parents[1] / "src" / "web" / "templates" / "index.html"
NODE = shutil.which("node")


# What the viewer's t() does for an English reader: the key itself, with {name} slots
# filled from params. Lifted helpers that label things call t(); their preludes add this.
ENGLISH_T = (
    "\nconst t = (key, params) => !params ? String(key) : String(key).replace("
    "/\\{(\\w+)\\}/g, (m, name) => params[name] == null ? m : String(params[name]));\n"
)


def template() -> str:
    return INDEX_HTML.read_text(encoding="utf-8")


def _balanced_end(html: str, start: int, open_char: str, close_char: str) -> int:
    """Index just past the bracket that closes the first ``open_char`` at or after ``start``.

    Skips string literals and comments well enough for the template's own code style
    (quotes, template literals, line and block comments).
    """
    i = html.index(open_char, start)
    depth = 0
    n = len(html)
    while i < n:
        c = html[i]
        if c in ("'", '"', "`"):
            quote = c
            i += 1
            while i < n and html[i] != quote:
                if html[i] == "\\":
                    i += 1
                i += 1
        elif c == "/" and html[i + 1] == "/":
            i = html.index("\n", i)
            continue
        elif c == "/" and html[i + 1] == "*":
            i = html.index("*/", i) + 2
            continue
        elif c == open_char:
            depth += 1
        elif c == close_char:
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    raise AssertionError(f"unbalanced {open_char}{close_char} after offset {start}")


def _unique_start(html: str, head: str) -> int:
    start = html.index(head)
    assert html.find(head, start + 1) == -1, f"{head!r} is not unique in the template"
    return start


def setup_call(html: str, head: str) -> str:
    """A statement such as ``const x = computed(`` up to the parenthesis closing that call.

    ``head`` must end with the opening parenthesis and be unique in the template.
    """
    assert head.endswith("("), head
    start = _unique_start(html, head)
    return html[start : _balanced_end(html, start + len(head) - 1, "(", ")")]


def const_function(html: str, name: str) -> str:
    """The ``const <name> = [async] (...) => { ... }`` definition from the template."""
    for head in (f"const {name} = async (", f"const {name} = ("):
        if head in html:
            start = _unique_start(html, head)
            arrow = html.index("=>", start)
            return html[start : _balanced_end(html, arrow, "{", "}")]
    raise AssertionError(f"no const arrow function named {name}")


def block(html: str, start_marker: str, end_marker: str) -> str:
    """The template text from ``start_marker`` up to (not including) ``end_marker``."""
    start = html.index(start_marker)
    return html[start : html.index(end_marker, start)]


def run_node(source: str) -> str:
    """Run ``source`` under node; fail the test with node's stderr when it exits non-zero."""
    if not NODE:
        pytest.skip("node is required to run the viewer helpers")
    with tempfile.TemporaryDirectory() as tmp:
        script = Path(tmp) / "viewer.js"
        script.write_text(source, encoding="utf-8")
        result = subprocess.run([NODE, str(script)], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr or result.stdout
    return result.stdout
