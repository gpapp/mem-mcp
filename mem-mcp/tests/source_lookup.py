"""Read app sources for tests that pin properties of the code itself.

Paths are relative to mem-mcp/ (the directory tests run from). Use these
instead of hard-coding one module's path: the monolith split moves code,
and a test's lookup should follow it while its assertions stay put.
"""
import ast
import os

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, "..", "src", "mem_mcp")
API = os.path.join(SRC, "api")


def read(relpath: str) -> str:
    with open(os.path.join(HERE, "..", relpath), "r", encoding="utf-8") as handle:
        return handle.read()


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
