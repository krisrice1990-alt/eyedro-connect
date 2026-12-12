"""Load pure integration modules by file path.

The integration package's __init__.py imports Home Assistant, which is not
installed in every test environment. api.py and energy.py have no HA
imports by design, so load them directly. These tests run under both
pytest and the standard-library unittest runner.
"""

import importlib.util
import pathlib
import sys

_COMPONENT = (
    pathlib.Path(__file__).resolve().parent.parent
    / "custom_components"
    / "eyedro"
)


def load(name):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, _COMPONENT / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module
