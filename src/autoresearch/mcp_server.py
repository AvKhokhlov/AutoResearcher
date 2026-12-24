import importlib
import sys

_target = importlib.import_module(".mcp.server", __package__)
sys.modules[__name__] = _target
_template_package = sys.modules.get(__package__)
if _template_package is not None:
    setattr(_template_package, "mcp_server", _target)

if __name__ == "__main__":
    _target.main()
