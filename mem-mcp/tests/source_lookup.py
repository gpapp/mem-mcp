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
    js_dir = os.path.join(TEMPLATES, "js")
    if os.path.isdir(js_dir):
        for name in sorted(os.listdir(js_dir)):
            if name.endswith(".js"):
                source += "\n" + read(os.path.join("templates", "js", name))
    return source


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
