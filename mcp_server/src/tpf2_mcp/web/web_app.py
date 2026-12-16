"""Compatibility import; maintained implementation is ui/backend/tpf2_ui/web_app.py."""
import importlib
import sys
sys.modules[__name__] = importlib.import_module("tpf2_ui.web_app")
