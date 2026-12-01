"""Apply the managed pytest path binding after native .pth processing."""

import importlib
import json
import os
import sys
from pathlib import Path

_CONTEXT = "ECI_PYTEST_CHILD_SITE"


def _configure_child():
    startup = Path(__file__).resolve().parent
    raw = os.environ.get(_CONTEXT)
    excluded = {startup}
    if raw:
        prefix, _, stale_paths = json.loads(raw)
        if Path(sys.prefix).resolve() == Path(prefix):
            excluded.update(Path(entry).resolve() for entry in stale_paths)
        else:
            os.environ.pop(_CONTEXT)
            inherited = os.environ.get("PYTHONPATH", "")
            os.environ["PYTHONPATH"] = os.pathsep.join(
                entry
                for entry in inherited.split(os.pathsep)
                if Path(entry).resolve() != startup
            )
    sys.path[:] = [entry for entry in sys.path if Path(entry).resolve() not in excluded]

    # Resume the ordinary sitecustomize import with our private path removed.
    current = sys.modules.pop(__name__)
    try:
        importlib.import_module(__name__)
    except ModuleNotFoundError as exc:
        if exc.name != __name__:
            raise
    finally:
        sys.modules.setdefault(__name__, current)


_configure_child()
