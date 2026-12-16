"""Compatibility import; maintained implementation is ui/backend/tpf2_ui/rail_live.py."""
import importlib
import sys
sys.modules[__name__] = importlib.import_module("tpf2_ui.rail_live")
