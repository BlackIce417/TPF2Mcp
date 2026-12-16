"""Standalone UI API entrypoint: python ui/backend/start_api.py."""
from __future__ import annotations
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT / 'mcp_server/src'))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from tpf2_ui.server import main

if __name__ == '__main__':
    main()
