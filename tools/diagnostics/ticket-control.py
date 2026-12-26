"""Live Phase 2 passenger ticketing controller & telemetry monitor."""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "mcp_server" / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from tpf2_mcp.transport import loader_telemetry as bus
from tpf2_mcp.transport import native_ipc as ipc

CHANNEL = "operational-telemetry-ticketing_status.json"


def _parse_od(text: str) -> tuple[int, int]:
    parts = text.split(":")
    if len(parts) != 2:
        raise argparse.ArgumentTypeError(f"OD pair must be origin_group:dest_group, got {text!r}")
    return int(parts[0]), int(parts[1])


def _read_status() -> dict:
    return bus.read_json_channel(CHANNEL)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="TPF2 Phase 2 native passenger ticketing control & monitor")
    parser.add_argument("--status", action="store_true", help="Read live ticketing status from shared memory")
    parser.add_argument("--ping", action="store_true", help="Query controller via IPC GET_TICKETING_STATUS")
    parser.add_argument("--watch", type=float, default=0.0, help="Watch live status for N seconds")
    parser.add_argument("--mode", choices=["off", "shadow", "active"], help="Set ticketing mode via IPC")
    parser.add_argument("--k", type=float, default=1.10, help="Max cost ratio k >= 1.0 (default 1.10)")
    parser.add_argument("--delta-max", type=float, default=300.0, help="Max absolute cost increase (default 300.0)")
    parser.add_argument("--epsilon", type=float, default=1.0, help="Anti-mode-stealing margin (default 1.0)")
    parser.add_argument("--safety", type=int, default=0, help="Safety seat margin S >= 0 (default 0)")
    parser.add_argument("--ttl-ms", type=int, default=600000, help="Pending reservation TTL in sim ms (default 600000)")
    parser.add_argument("--od", action="append", type=_parse_od, default=[], help="Allowlist OD pair origin:dest (repeatable)")
    parser.add_argument("--line", action="append", type=int, default=[], help="Allowlist source line_id (repeatable)")
    parser.add_argument("--reset-stats", action="store_true", help="Reset ticketing counters on config apply")
    args = parser.parse_args(argv)

    if args.mode is not None:
        payload = ipc.pack_ticketing_config(
            args.mode,
            max_cost_ratio=args.k,
            max_cost_delta=args.delta_max,
            mode_margin=args.epsilon,
            safety_margin=args.safety,
            pending_ttl_ms=args.ttl_ms,
            od_allowlist=args.od,
            line_allowlist=args.line,
            reset_stats=args.reset_stats,
        )
        reply = ipc.send_command(ipc.CMD_SET_TICKETING_CONFIG, payload)
        print(json.dumps({"command": "SET_TICKETING_CONFIG", "reply": reply}, ensure_ascii=False, indent=2))
        if reply.get("result") != 0:
            return 1

    if args.ping:
        reply = ipc.send_command(ipc.CMD_GET_TICKETING_STATUS, b"")
        print(json.dumps({"command": "GET_TICKETING_STATUS", "reply": reply}, ensure_ascii=False, indent=2))
        if reply.get("result") != 0:
            return 1

    if args.watch > 0:
        deadline = time.monotonic() + args.watch
        last_seq = -1
        while time.monotonic() < deadline:
            try:
                data = _read_status()
                seq = data.get("sample_sequence", -1)
                if seq != last_seq:
                    last_seq = seq
                    st = data.get("stats", {})
                    lg = data.get("ledger", {})
                    print(
                        f"seq={seq} mode={data.get('mode')} lines={lg.get('controlled_lines')} "
                        f"par_od={lg.get('parallel_od_pairs')} res(p/w/l)="
                        f"{lg.get('reservations_pending')}/{lg.get('reservations_waiting')}/{lg.get('reservations_leaving')} "
                        f"eval={st.get('evaluated_passengers')} rail={st.get('native_rail_winners')} "
                        f"ovf={st.get('source_overflows')} sec={st.get('secondary_searches')} "
                        f"shadow={st.get('shadow_would_divert')} active={st.get('active_diverted')} "
                        f"mode_blk={st.get('blocked_by_mode_gate')} max_ms={st.get('max_batch_ms')}",
                        flush=True,
                    )
            except Exception as exc:
                print(f"read_error={exc}", flush=True)
            time.sleep(0.5)
        return 0

    if args.status or (args.mode is None and not args.ping):
        data = _read_status()
        print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
