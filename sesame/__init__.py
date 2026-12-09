"""sesame -- iOS location simulation with constant-speed route playback."""

import os
import sys
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _installed_version

try:
    # e.g. "0.1.1.dev142+g9e6b07c": the git commit it was built from.
    __version__ = _installed_version("sesame")
except PackageNotFoundError:  # running from a tree that was never installed
    __version__ = "0.0.0"


def _no_bytecode_as_root() -> None:
    """Keep root from writing ``__pycache__`` into the install.

    The daemon commands run as root out of the user's own environment. Python
    would otherwise create ``__pycache__`` directories there owned by root,
    and the next ``pipx upgrade`` / ``uv tool upgrade`` / ``uv sync`` -- run as
    the user -- dies with "Permission denied" trying to remove them. The
    environment variable carries the same to tunneld, which those commands
    start as a child process.
    """
    if os.geteuid() == 0:
        sys.dont_write_bytecode = True
        os.environ["PYTHONDONTWRITEBYTECODE"] = "1"


_no_bytecode_as_root()
