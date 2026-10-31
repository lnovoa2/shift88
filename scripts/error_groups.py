"""Exception groups for paths that must degrade instead of aborting.

``BEST_EFFORT`` lists the failures that I/O, parsing, lazy imports, subprocesses and
project configuration can legitimately raise. Anything else (``AssertionError``,
``NameError``, ``MemoryError``...) is a programming error and propagates.
"""
from __future__ import annotations

import sqlite3
import subprocess

try:
    import yaml

    _YAML_ERRORS: tuple = (yaml.YAMLError,)
except ImportError:  # pragma: no cover - PyYAML is a hard dependency of the engine
    _YAML_ERRORS = ()

BEST_EFFORT: tuple = (
    OSError,
    ValueError,
    LookupError,
    TypeError,
    AttributeError,
    RuntimeError,
    ImportError,
    subprocess.SubprocessError,
    sqlite3.Error,
    *_YAML_ERRORS,
)
