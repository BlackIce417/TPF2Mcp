"""Compatibility launcher; UI API is maintained under ui/backend/."""
from pathlib import Path
import sys
ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT/'mcp_server/src'))
sys.path.insert(0,str(ROOT/'ui/backend'))
from tpf2_ui.server import main, create_app, create_web_app, RailMapState
if __name__=='__main__':
    main()
