"""Compatibility imports for the relocated UI backend."""
import sys
from tpf2_mcp.common.paths import runtime_root
_backend = str(runtime_root() / "ui" / "backend")
if _backend not in sys.path:
    sys.path.insert(0, _backend)
