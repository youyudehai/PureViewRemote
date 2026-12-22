"""Utilities for isolated desktop tests."""
from contextlib import contextmanager
import os
import sys
from unittest.mock import Mock


@contextmanager
def desktop_imports():
    """Stub only the native input driver on non-Windows test hosts.

    Restoring a whole sys.modules snapshot can unload Tk and Pillow while
    widgets still reference them, creating duplicate fonts and plugin registries.
    """
    if os.name == "nt" or "input_win" in sys.modules:
        yield
        return
    sys.modules["input_win"] = Mock(name="input_win")
    try:
        yield
    finally:
        del sys.modules["input_win"]


def destroy_tk_root(root):
    """Remove delayed callbacks before the next test runs Tk on the same thread."""
    # Tk.destroy deletes the Python command bound to a timer but Tcl can
    # still try to invoke it in another test's event loop (e.g. host status).
    for timer in root.tk.splitlist(root.tk.call("after", "info")):
        root.after_cancel(timer)
    root.destroy()
