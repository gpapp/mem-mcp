"""Read app sources for tests that pin properties of the code itself.

Paths are relative to mem-mcp/ (the directory tests run from). Use these
instead of hard-coding one module's path: the monolith split moves code,
and a test's lookup should follow it while its assertions stay put.
"""
import ast
import os
import re

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, "..", "src", "mem_mcp")
API = os.path.join(SRC, "api")
TEMPLATES = os.path.join(HERE, "..", "templates")

_INCLUDE = re.compile(r'\{%\s*include\s+"([^"]+)"\s*%\}')
_SCRIPT_SRC = re.compile(r'<script src="[^"]*?/js/([A-Za-z0-9_]+\.js)"></script>')


def read(relpath: str) -> str:
    with open(os.path.join(HERE, "..", relpath), "r", encoding="utf-8") as handle:
        return handle.read()


def dashboard_source() -> str:
    """The dashboard front end as one text, in document order.

    dashboard.html is an entry template: the page sections live in
    ``partials/*.html`` and the script will live in ``js/*.js``. A test that
    looks for a string, or slices between two markers, must read this rather
    than one file, or a pure move reads as a deletion. ``partials/`` includes
    are expanded in place so marker order still holds; any other include
    (the chat tab) stays literal, exactly as it appeared in the page text.
    The js files are appended last because the script is moving out of the
    page, and a lookup should not care which file a function landed in.
    """
    def expand(name):
        def _replace(match):
            target = match.group(1)
            if not target.startswith("partials/"):
                return match.group(0)
            return expand(target)
        return _INCLUDE.sub(_replace, read(os.path.join("templates", name)))

    source = expand("dashboard.html")
    # In <script src> order, not sorted(): the js files run in the order the
    # page loads them, and a marker-based slice must see that order.
    for name in dashboard_script_names():
        source += "\n" + read(os.path.join("templates", "js", name))
    return source


def dashboard_script_names() -> list:
    """The js files dashboard.html loads, in load order (``js/`` dir names)."""
    return _SCRIPT_SRC.findall(read(os.path.join("templates", "dashboard.html")))


def dashboard_js() -> str:
    """Every executable dashboard script, in the order the page loads them.

    The js files come first (in ``<script src>`` order), then the inline
    remainder still in dashboard.html. For a harness that executes the text,
    order matters: core.js must run before the inline script that reads its
    bindings. For text lookups that do not care about order, use
    ``dashboard_source()``.
    """
    page = read(os.path.join("templates", "dashboard.html"))
    inline = "\n".join(
        match.group(1)
        for match in re.finditer(r"<script>(.*?)</script>", page, re.S))
    parts = [read(os.path.join("templates", "js", name))
             for name in dashboard_script_names()]
    parts.append(inline)
    return "\n".join(parts)


def template_text(relpath: str) -> str:
    """One template's text, with the dashboard entry resolved to the whole front end.

    ``dashboard.html`` is an entry template: its page sections and overlays live
    in ``partials/`` and its JS in ``js/``. A lookup that reads the entry file
    alone silently stops finding a function once it moves, so anything reading
    the dashboard by path should come through here.
    """
    if relpath.replace(os.sep, "/") == "templates/dashboard.html":
        return dashboard_source()
    return read(relpath)


def api_source() -> str:
    """Every api module's source, concatenated (for 'must not appear' checks)."""
    parts = []
    for name in sorted(os.listdir(API)):
        if name.endswith(".py"):
            with open(os.path.join(API, name), "r", encoding="utf-8") as handle:
                parts.append(handle.read())
    return "\n".join(parts)


def lift(relpath: str, name: str, namespace: dict):
    """Exec one top-level def/class named `name` from `relpath` into namespace."""
    source = read(relpath)
    tree = ast.parse(source)
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) \
                and node.name == name:
            exec(compile(ast.Module(body=[node], type_ignores=[]),
                         relpath, "exec"), namespace)
            return namespace[name]
    raise AssertionError(f"{name} is not defined in {relpath}")
