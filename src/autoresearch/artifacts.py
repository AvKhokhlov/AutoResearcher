import importlib
import sys

_target = importlib.import_module(".experiments_tracker.artifacts", __package__)
sys.modules[__name__] = _target
_template_package = sys.modules.get(__package__)
if _template_package is not None:
    setattr(_template_package, "artifacts", _target)
