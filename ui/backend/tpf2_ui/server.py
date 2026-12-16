"""Construct and run the UI JSON API; no MCP server is started."""
import argparse
from pathlib import Path
import uvicorn
from tpf2_mcp.common.config import bridge_dir
from .web_app import create_web_app
from .web_state import RailMapState

ROOT = Path(__file__).resolve().parents[3]

def create_app(state, *, manage_watcher=False, serve_frontend=False):
    return create_web_app(state, manage_watcher=manage_watcher, serve_frontend=serve_frontend)

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host',default='127.0.0.1')
    parser.add_argument('--port',type=int,default=8765)
    parser.add_argument('--data-directory',type=Path,default=ROOT/'var/rail-map')
    parser.add_argument('--bridge-directory',type=Path,default=None)
    parser.add_argument('--live-poll-seconds',type=float,default=.2)
    args=parser.parse_args()
    directory=args.data_directory.resolve();directory.mkdir(parents=True,exist_ok=True)
    bridge=(args.bridge_directory or bridge_dir()).resolve()
    state=RailMapState(directory,bridge,ROOT/'tools/visualization/export-rail-network-map.py',args.live_poll_seconds)
    uvicorn.run(create_app(state,manage_watcher=True,serve_frontend=True),host=args.host,port=args.port,log_level='info')
