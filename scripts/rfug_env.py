"""Standalone-pipeline path configuration.

The RST User Guide *source* is external to this repository. Its resolved
location is provided by the ``RFUG_RST_SRC`` environment variable, which the
CLI (``rf-ug-convert``) sets after resolving either a local directory or a
remote git repository. When the variable is unset, the wrapped default
expression is used, preserving the original in-tree behaviour so scripts stay
runnable on their own.

Generated Markdown output stays under ``<repo>/docs`` (resolved by each script
relative to its own location); the CLI copies it to the user's ``--out``.
"""
import os
from pathlib import Path


def rst_source(default):
    """Return the RST source directory.

    ``RFUG_RST_SRC`` wins when set; otherwise the caller's original default
    expression (already a Path) is returned unchanged.
    """
    env = os.environ.get("RFUG_RST_SRC")
    if env:
        return Path(env)
    return Path(default)
