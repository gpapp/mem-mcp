"""Regression suites. Running as `tests.test_*` from the package root
puts the package dir and scripts/ on sys.path so suites can import
sibling test modules and dev scripts by their bare names, as they
could when everything was flat."""

import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
for _p in (_HERE, _ROOT, os.path.join(_ROOT, "scripts"),
           os.path.join(_ROOT, "src", "mem_mcp", "core"),
           os.path.join(_ROOT, "src", "mem_mcp", "domain"),
           os.path.join(_ROOT, "src", "mem_mcp", "api")):
    if _p not in sys.path:
        sys.path.insert(0, _p)
