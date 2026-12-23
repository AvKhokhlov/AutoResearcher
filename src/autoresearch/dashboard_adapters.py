import importlib
import sys

_target = importlib.import_module(".dashboard.adapters", __package__)
sys.modules[__name__] = _target
_template_package = sys.modules.get(__package__)
if _template_package is not None:
    setattr(_template_package, "dashboard_adapters", _target)
