"""Run from the repository root. JSON output goes to stdout only."""
import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "mcp_server" / "src"))
from tpf2_mcp.services import ticket_shadow as shadow


def read(path):
    return json.loads(path.read_bytes())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--live", action="store_true", help="read verified train/position frames and auto-bind rail_waiting when available")
    source.add_argument("--snapshot", type=Path, help="normalized shadow input")
    source.add_argument("--archive", type=Path, help="archived rail per_train/by_od audit")
    parser.add_argument("--state", type=Path, help="matching static state.json for --archive")
    parser.add_argument("--demand", type=Path, help="optional OD scenarios for --live. External waiting rows are replay, not native evidence")
    parser.add_argument("--frames", type=int, default=1, help="number of distinct live snapshots (1..100)")
    parser.add_argument("--seconds", type=int, help="read-only continuous health check, no game commands")
    args = parser.parse_args()
    if args.seconds is not None and (not args.live or args.frames != 1 or args.demand or not 1 <= args.seconds <= 3600):
        parser.error("--seconds requires --live and 1..3600 seconds without --frames or --demand")
    if not args.live and args.frames != 1:
        parser.error("--frames requires --live")
    if args.seconds is not None:
        result = shadow.monitor_live(args.seconds)
    elif args.snapshot:
        result = shadow.normalized(read(args.snapshot))
    elif args.archive:
        if not args.state:
            parser.error("--archive requires --state")
        index, names, trains, demand = shadow.archive(read(args.state), read(args.archive))
        result = shadow.report(index, names, trains, demand, 0)
        result["source"] = "ARCHIVED_OD_OBSERVATIONS_ONLY"
    else:
        result = shadow.sample_live(args.frames, read(args.demand) if args.demand else None)
    print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
    if args.seconds is not None and result["summary"]["acceptance"] != "PASS":
        raise SystemExit(2)


if __name__ == "__main__":
    main()
