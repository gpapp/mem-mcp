"""Regression suites. Running as `tests.test_*` from the package root
puts the package dir and scripts/ on sys.path so suites can import
sibling test modules and dev scripts by their bare names, as they
could when everything was flat."""

import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (_HERE, os.path.dirname(_HERE), os.path.join(os.path.dirname(_HERE), "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)
