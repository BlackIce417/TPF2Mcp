"""Native Phase 2 passenger ticketing status, corridor enrichment, and IPC control service."""
from __future__ import annotations

import math
import threading
import time
from typing import Any, Callable

from tpf2_mcp.services import ticket_shadow
from tpf2_mcp.transport import loader_telemetry as bus
from tpf2_mcp.transport import native_ipc as ipc

TICKETING_STATUS_CHANNEL = "operational-telemetry-ticketing_status.json"
STATE_CHANNEL = "state.json"

DEFAULT_MAX_COST_RATIO = 1.50
DEFAULT_MAX_COST_DELTA = 450.0
DEFAULT_MODE_MARGIN = 1.0
DEFAULT_SAFETY_MARGIN = 0
DEFAULT_PENDING_TTL_MS = 600_000
MAX_ALLOWLIST_ENTRIES = 32
VALID_MODES = ("off", "shadow", "active")


def _extract_world_catalog(world: dict[str, Any] | None) -> tuple[dict[int, str], dict[int, str], list[dict[str, Any]], list[dict[str, Any]]]:
    """Extract rail line names, station group names, and UI selector catalogs from state.json."""
    if not isinstance(world, dict):
        return {}, {}, [], []

    station_names: dict[int, str] = {}
    for sg in world.get("station_groups") or world.get("stations") or []:
        if not isinstance(sg, dict):
            continue
        gid = sg.get("entity_id") or sg.get("id") or sg.get("station_group_id")
        if isinstance(gid, int) and gid > 0:
            name = str(sg.get("name") or f"SG#{gid}")
            station_names[gid] = name

    line_names: dict[int, str] = {}
    line_stops: dict[int, list[int]] = {}
    explicit_rail_lines: set[int] = set()

    # Infer passenger rail lines from vehicles in state.json (same truth source as ticket_shadow).
    passenger_rail_from_vehicles: set[int] = set()
    for veh in world.get("vehicles") or []:
        if not isinstance(veh, dict):
            continue
        lid = veh.get("line_id")
        if not isinstance(lid, int) or lid <= 0:
            continue
        carrier = str(veh.get("carrier") or veh.get("transport_mode") or "").upper()
        pcap = veh.get("passenger_capacity")
        if pcap is None:
            caps = veh.get("capacities")
            if isinstance(caps, dict):
                pcap = caps.get("PASSENGERS") or caps.get("passengers") or caps.get("0") or 0
        if carrier == "RAIL" and isinstance(pcap, (int, float)) and pcap > 0:
            passenger_rail_from_vehicles.add(lid)

    for ln in world.get("lines") or []:
        if not isinstance(ln, dict):
            continue
        lid = ln.get("entity_id") or ln.get("id")
        if not isinstance(lid, int) or lid <= 0:
            continue
        name = str(ln.get("name") or f"L{lid}")
        line_names[lid] = name

        carriers = ln.get("carriers") or ln.get("vehicle_types") or []
        is_rail = False
        if isinstance(carriers, dict):
            is_rail = bool(carriers.get("RAIL") or carriers.get("rail"))
        elif isinstance(carriers, (list, tuple)):
            is_rail = any(str(c).upper() == "RAIL" for c in carriers)
        else:
            mode = str(ln.get("carrier") or ln.get("transport_mode") or ln.get("type") or "").upper()
            is_rail = mode == "RAIL"
        if not is_rail and str(ln.get("carrier") or "").upper() == "RAIL":
            is_rail = True

        stops = ln.get("stops") or []
        stop_groups: list[int] = []
        for s in stops:
            if isinstance(s, dict):
                gid = s.get("station_group_id") or s.get("group_id") or s.get("station_id")
                sname = s.get("station_group_name") or s.get("station_name") or s.get("name")
                if isinstance(gid, int) and gid > 0:
                    stop_groups.append(gid)
                    if sname and gid not in station_names:
                        station_names[gid] = str(sname)
            elif isinstance(s, int) and s > 0:
                stop_groups.append(s)
        line_stops[lid] = stop_groups
        if is_rail:
            explicit_rail_lines.add(lid)

    selected_line_ids = explicit_rail_lines | passenger_rail_from_vehicles
    if not selected_line_ids:
        selected_line_ids = set(line_names.keys())

    rail_lines: list[dict[str, Any]] = []
    served_groups: set[int] = set()
    for lid in selected_line_ids:
        if lid not in line_names:
            continue
        sg_list = line_stops.get(lid) or []
        rail_lines.append({
            "line_id": lid,
            "name": line_names[lid],
            "stop_count": len(sg_list),
        })
        served_groups.update(sg_list)

    if not served_groups:
        served_groups.update(station_names.keys())

    rail_lines.sort(key=lambda item: (item["name"], item["line_id"]))
    groups_catalog = [
        {"group_id": gid, "name": station_names.get(gid, f"SG#{gid}")}
        for gid in sorted(served_groups)
    ]
    groups_catalog.sort(key=lambda item: (item["name"], item["group_id"]))
    return line_names, station_names, rail_lines, groups_catalog


def _find_turnaround_indices(stop_names: list[str], line_name: str = "") -> list[int]:
    """Identify the two turnaround stop indices on an out-and-back line (including asymmetric one-way stops)."""
    n = len(stop_names)
    if n < 2:
        return []
    if n == 2:
        return [0, 1]
    if len(set(stop_names)) == n:
        return []  # Pure ring/loop line (all stops distinct)

    # 1. Exact symmetric reversals: prev == next (e.g. C -> D -> C)
    exact: list[int] = []
    for i in range(n):
        if stop_names[(i - 1) % n] == stop_names[(i + 1) % n] and stop_names[i] != stop_names[(i - 1) % n]:
            exact.append(i)
    if len(exact) == 2:
        return sorted(exact)

    # 2. Asymmetric reversals (one-way stop next to a terminal): find minimal repeated-station brackets
    brackets: list[tuple[int, int]] = []
    for i in range(n):
        for span in range(2, n):
            j = (i + span) % n
            if stop_names[i] == stop_names[j]:
                # Ensure no repeated station strictly inside (i, j)
                inside = [stop_names[(i + k) % n] for k in range(1, span)]
                if len(set(inside)) == len(inside) and stop_names[i] not in inside:
                    brackets.append((i, span))
                break

    # Keep only minimal (non-containing) brackets
    turnarounds: list[int] = []
    for i, span in brackets:
        inside_indices = [(i + k) % n for k in range(1, span)]
        # Skip if another smaller bracket is strictly contained inside
        contained = False
        for oi, ospan in brackets:
            if ospan < span:
                o_set = {(oi + k) % n for k in range(ospan + 1)}
                my_set = {(i + k) % n for k in range(span + 1)}
                if o_set.issubset(my_set):
                    contained = True
                    break
        if contained:
            continue
        # Pick the turnaround inside this bracket:
        # Prefer exact symmetric center, else station mentioned in line_name, else midpoint.
        chosen = None
        if span == 2:
            chosen = inside_indices[0]
        elif line_name:
            for idx in inside_indices:
                if stop_names[idx] and stop_names[idx] in line_name:
                    chosen = idx
                    break
        if chosen is None:
            chosen = inside_indices[len(inside_indices) // 2]
        if chosen not in turnarounds:
            turnarounds.append(chosen)

    if len(turnarounds) == 2:
        return sorted(turnarounds)
    return sorted(exact) if len(exact) == 2 else []


def _direction_terminal(stop_names: list[str], stop_index: int, line_name: str = "") -> tuple[str, bool]:
    """Infer turnaround terminal station (or loop next stop) for a directed stop_index."""
    n = len(stop_names)
    if n < 2 or not (0 <= stop_index < n):
        return "", False
    if n == 2:
        return stop_names[1 - stop_index], False
    if len(set(stop_names)) == n:
        return stop_names[(stop_index + 1) % n], True

    turns = _find_turnaround_indices(stop_names, line_name)
    if len(turns) == 2:
        t0, t1 = turns[0], turns[1]
        # Stops in [t0, t1) head toward t1; stops in [t1, t0) (cyclic) head toward t0.
        if t0 <= stop_index < t1:
            return stop_names[t1], False
        return stop_names[t0], False

    seen = {stop_names[stop_index]}
    last = stop_names[stop_index]
    for step in range(1, n):
        cand = stop_names[(stop_index + step) % n]
        if cand in seen:
            return last, False
        seen.add(cand)
        last = cand
    return stop_names[(stop_index + 1) % n], True


def _extract_world_meta(world: dict[str, Any] | None) -> tuple[dict[int, list[str]], dict[int, float]]:
    """Extract ordered stop station names and frequency_seconds per line from state.json."""
    if not isinstance(world, dict):
        return {}, {}
    station_names: dict[int, str] = {}
    for sg in world.get("station_groups") or world.get("stations") or []:
        if not isinstance(sg, dict):
            continue
        gid = sg.get("entity_id") or sg.get("id") or sg.get("station_group_id")
        if isinstance(gid, int) and gid > 0:
            station_names[gid] = str(sg.get("name") or f"SG#{gid}")

    line_stop_names: dict[int, list[str]] = {}
    line_freq: dict[int, float] = {}
    for ln in world.get("lines") or []:
        if not isinstance(ln, dict):
            continue
        lid = ln.get("entity_id") or ln.get("id")
        if not isinstance(lid, int) or lid <= 0:
            continue
        freq = ln.get("frequency_seconds")
        if isinstance(freq, (int, float)) and math.isfinite(freq) and freq > 0:
            line_freq[lid] = float(freq)
        names: list[str] = []
        for s in ln.get("stops") or []:
            if isinstance(s, dict):
                gid = s.get("station_group_id") or s.get("group_id") or s.get("station_id")
                sname = s.get("station_group_name") or s.get("station_name") or s.get("name")
                if not sname and isinstance(gid, int):
                    sname = station_names.get(gid)
                names.append(str(sname or "?"))
            elif isinstance(s, int):
                names.append(station_names.get(s, f"SG#{s}"))
        if names:
            line_stop_names[lid] = names
    return line_stop_names, line_freq


def _compute_stop_eta(
    *,
    stop_index: int,
    stop_count: int,
    vehicle_id: int | None,
    leg_seconds: float,
    pos_by_id: dict[int, dict[str, Any]],
    edge_progress_by_id: dict[int, tuple[int, int]],
) -> tuple[str, int | None, float | None]:
    """Compute honest live ETA for the next arriving train at (line, stop_index)."""
    if not vehicle_id or vehicle_id not in pos_by_id or stop_count < 2 or not (0 <= stop_index < stop_count):
        return "UNKNOWN", None, None
    vp = pos_by_id[vehicle_id]
    if vp.get("user_stopped") is True or vp.get("no_path") is True:
        return "STOPPED", None, None
    t_stop = vp.get("stop_index")
    raw_st = vp.get("raw_state")
    if type(t_stop) is not int or not (0 <= t_stop < stop_count) or type(raw_st) is not int:
        return "UNKNOWN", None, None
    doors = vp.get("doors_open")
    t_close = vp.get("time_until_close_doors")
    close_s = float(t_close) if isinstance(t_close, (int, float)) and math.isfinite(t_close) and t_close > 0 else None

    delta = (stop_index - t_stop) % stop_count
    if delta == 0 and raw_st == 2 and doors is True:
        return "ARRIVED", 0, close_s

    if leg_seconds <= 0:
        return "UNKNOWN", None, close_s

    if raw_st == 2 and doors is True:
        cur_rem = close_s if close_s is not None else 10.0
        eta = max(1, int(round(cur_rem + delta * leg_seconds)))
        return "ESTIMATED", eta, close_s
    if raw_st == 2 and doors is False:
        legs_after = (stop_index - (t_stop + 1)) % stop_count
        eta = max(1, int(round((legs_after + 1) * leg_seconds)))
        return "ESTIMATED", eta, None

    # Moving / approaching target t_stop
    prog = edge_progress_by_id.get(vehicle_id)
    if prog and prog[1] > 0 and 0 <= prog[0] < prog[1]:
        rem_frac = max(0.05, min(1.0, (prog[1] - prog[0]) / prog[1]))
    elif vp.get("approaching_station"):
        rem_frac = 0.15
    else:
        rem_frac = 0.5
    eta = max(1, int(round((rem_frac + delta) * leg_seconds)))
    if delta == 0 and eta <= 15:
        return "ARRIVING", eta, None
    return "ESTIMATED", eta, None


def _build_corridor_view(
    frame: dict[str, Any],
    line_names: dict[int, str],
    station_names: dict[int, str],
    *,
    line_stop_names: dict[int, list[str]] | None = None,
    line_freq: dict[int, float] | None = None,
    pos_by_id: dict[int, dict[str, Any]] | None = None,
    edge_progress_by_id: dict[int, tuple[int, int]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    """Build clean UI/MCP corridor & stop-visit summaries from a live ticket_shadow frame."""
    stop_visits_raw = frame.get("stop_visits") or []
    waiting_by_line_stop: dict[tuple[int, int], int] = {}
    waiting_by_line_station: dict[tuple[int, str], int] = {}
    stop_visits: list[dict[str, Any]] = []

    l_stops = line_stop_names or {}
    l_freq = line_freq or {}
    p_map = pos_by_id or {}
    e_map = edge_progress_by_id or {}

    trains_per_line: dict[int, int] = {}
    for vp in p_map.values():
        vlid = vp.get("line_id")
        if isinstance(vlid, int) and vlid > 0:
            trains_per_line[vlid] = trains_per_line.get(vlid, 0) + 1

    for sv in stop_visits_raw:
        if not isinstance(sv, dict):
            continue
        lid = int(sv.get("line_id") or 0)
        sidx = sv.get("stop_index")
        station = str(sv.get("station") or "")
        next_station = str(sv.get("destination") or "")
        waiting = int(sv.get("waiting") or 0)
        net_free = sv.get("net_free")
        if lid and isinstance(sidx, int):
            waiting_by_line_stop[(lid, sidx)] = waiting
        if lid and station:
            key = (lid, station)
            waiting_by_line_station[key] = max(waiting_by_line_station.get(key, 0), waiting)

        snames = l_stops.get(lid) or []
        lname = line_names.get(lid, f"L{lid}")
        terminal, is_loop = _direction_terminal(snames, sidx, lname) if isinstance(sidx, int) else ("", False)
        if not terminal:
            terminal = next_station

        freq = l_freq.get(lid, 0.0)
        n_stops = len(snames)
        nt = max(1, trains_per_line.get(lid, 1))
        leg_s = (freq * nt) / n_stops if (freq > 0 and n_stops >= 2) else 0.0
        vid = sv.get("vehicle_id")
        eta_status, eta_seconds, close_s = _compute_stop_eta(
            stop_index=sidx if isinstance(sidx, int) else -1,
            stop_count=n_stops,
            vehicle_id=int(vid) if isinstance(vid, int) else None,
            leg_seconds=leg_s,
            pos_by_id=p_map,
            edge_progress_by_id=e_map,
        )

        stop_visits.append({
            "line_id": lid,
            "line_name": line_names.get(lid, f"L{lid}"),
            "stop_index": sidx,
            "station": station,
            "destination": next_station,
            "terminal": terminal,
            "is_loop": is_loop,
            "vehicle_id": vid,
            "waiting": waiting,
            "net_free": net_free,
            "eta_status": eta_status,
            "eta_seconds": eta_seconds,
            "time_until_close_doors": round(close_s, 1) if close_s is not None else None,
            "ambiguous": vid is None and bool(sv.get("candidates")),
            "candidates": list(sv.get("candidates") or []),
        })
    stop_visits.sort(key=lambda s: (-(s["waiting"] or 0), s["net_free"] is not None, s["line_id"]))

    def _lookup_waiting(lid: int, segments: list[Any], station_name: str) -> int:
        if segments and isinstance(segments[0], int):
            exact = waiting_by_line_stop.get((lid, segments[0]))
            if exact is not None:
                return exact
        return waiting_by_line_station.get((lid, station_name), 0)

    corridors: list[dict[str, Any]] = []
    for row in frame.get("results") or []:
        if not isinstance(row, dict):
            continue
        lid = int(row.get("line_id") or 0)
        orig_id = int(row.get("origin") or 0)
        dest_id = int(row.get("destination") or 0)
        orig_name = str(row.get("origin_name") or station_names.get(orig_id, f"SG#{orig_id}"))
        dest_name = str(row.get("destination_name") or station_names.get(dest_id, f"SG#{dest_id}"))
        opts = row.get("options") or []
        src_opt = next((o for o in opts if isinstance(o, dict) and o.get("reason") == "ORIGINAL"), None)
        src_quota = src_opt.get("quota") if src_opt else None
        src_vehicle_id = src_opt.get("vehicle_id") if src_opt else None
        src_segments = list(src_opt.get("segments") or []) if src_opt else []
        src_waiting = _lookup_waiting(lid, src_segments, orig_name)

        alts: list[dict[str, Any]] = []
        for o in opts:
            if not isinstance(o, dict) or o.get("line_id") == lid:
                continue
            alid = int(o.get("line_id") or 0)
            asegs = list(o.get("segments") or [])
            alts.append({
                "line_id": alid,
                "line_name": line_names.get(alid, f"L{alid}"),
                "waiting": _lookup_waiting(alid, asegs, orig_name),
                "quota": o.get("quota"),
                "vehicle_id": o.get("vehicle_id"),
                "segments": asegs,
                "reason": o.get("reason"),
            })
        alts.sort(key=lambda a: (-(a["quota"] if isinstance(a["quota"], int) else -1), a["line_id"]))
        has_parallel = len(alts) > 0
        has_parallel_seats = any(isinstance(a["quota"], int) and a["quota"] > 0 for a in alts)
        congested = (src_quota == 0) or (src_waiting >= 50)

        corridors.append({
            "line_id": lid,
            "line_name": line_names.get(lid, f"L{lid}"),
            "origin_group_id": orig_id,
            "origin_name": orig_name,
            "dest_group_id": dest_id,
            "dest_name": dest_name,
            "source_quota": src_quota,
            "source_waiting": src_waiting,
            "source_vehicle_id": src_vehicle_id,
            "source_segments": src_segments,
            "has_parallel": has_parallel,
            "has_parallel_seats": has_parallel_seats,
            "congested": congested,
            "parallel_alternatives": alts,
        })

    corridors.sort(
        key=lambda c: (
            not (c["congested"] and c["has_parallel_seats"]),
            not c["congested"],
            not c["has_parallel"],
            -(c["source_waiting"] or 0),
            c["line_id"],
        )
    )

    health = frame.get("health") or {}
    coverage = frame.get("coverage") or {}
    quality = frame.get("quality") or {}
    summary = {
        "line_count": frame.get("line_count"),
        "train_count": frame.get("train_count"),
        "sample_sequence": frame.get("sample_sequence"),
        "game_seconds": frame.get("game_seconds"),
        "stop_visits_count": coverage.get("stop_visits"),
        "available_next_runs": coverage.get("available_next_runs"),
        "next_run_fraction": coverage.get("next_run_fraction"),
        "queue_source": frame.get("queue_source"),
        "queue_status": frame.get("queue_status"),
        "rail_waiting_status": health.get("rail_waiting_status"),
        "rail_waiting_ms": health.get("rail_waiting_ms"),
        "cross_thread_writes": health.get("cross_thread_writes"),
        "doors_unverified": (frame.get("states") or {}).get("DOORS_UNVERIFIED", 0),
        "ambiguous_next_runs": quality.get("AMBIGUOUS_NEXT_RUN", 0),
        "unassigned_queue_lines": quality.get("UNASSIGNED_QUEUE", 0),
    }
    return corridors, stop_visits, summary


class TicketingService:
    """Shared service for MCP tools and FastAPI UI endpoints controlling Phase 2 ticketing."""

    def __init__(
        self,
        *,
        read_json_channel: Callable[[str], dict[str, Any]] | None = None,
        send_command: Callable[[int, bytes], dict[str, Any]] | None = None,
        sample_live: Callable[[int], dict[str, Any]] | None = None,
        corridor_cache_ttl_s: float = 1.5,
    ) -> None:
        self._read_json = read_json_channel or bus.read_json_channel
        self._send_command = send_command or ipc.send_command
        self._sample_live = sample_live or (lambda n: ticket_shadow.sample_live(n, timeout_s=2.0))
        self._corridor_cache_ttl_s = max(0.0, float(corridor_cache_ttl_s))
        self._lock = threading.Lock()
        self._applied_od_allowlist: list[list[int]] = []
        self._applied_line_allowlist: list[int] = []
        self._corridor_cache: tuple[float, list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]] | None = None

    def _read_world_safe(self) -> dict[str, Any] | None:
        try:
            data = self._read_json(STATE_CHANNEL)
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    def _read_raw_status(self) -> tuple[dict[str, Any] | None, str | None]:
        try:
            data = self._read_json(TICKETING_STATUS_CHANNEL)
        except Exception as exc:
            return None, str(exc)
        if not isinstance(data, dict):
            return None, "INVALID_TICKETING_STATUS_PAYLOAD"
        return data, None

    def _read_eta_inputs(self) -> tuple[dict[int, dict[str, Any]], dict[int, tuple[int, int]], dict[int, dict[str, int]]]:
        pos_by_id: dict[int, dict[str, Any]] = {}
        edge_progress_by_id: dict[int, tuple[int, int]] = {}
        fleet_by_line: dict[int, dict[str, int]] = {}
        try:
            pos = self._read_json(ticket_shadow.POSITIONS)
            if isinstance(pos, dict):
                for vp in pos.get("vehicles") or []:
                    if isinstance(vp, dict) and isinstance(vp.get("entity_id"), int):
                        pos_by_id[int(vp["entity_id"])] = vp
        except Exception:
            pass
        if self._read_json is bus.read_json_channel:
            try:
                raw_bin = bus._read_bus_payload(bus.CHANNEL_KEY)
                _, wrappers = ticket_shadow._totals(raw_bin)
                for tw in wrappers:
                    edge_progress_by_id[int(tw.entity_id)] = (int(tw.path_edge_index), int(tw.path_edge_count))
                    if tw.flags & bus.TrainFlags.PASSENGER:
                        lid = int(tw.line_entity_id)
                        if lid > 0:
                            rec = fleet_by_line.setdefault(lid, {"trains": 0, "load": 0, "capacity": 0})
                            rec["trains"] += 1
                            rec["load"] += max(0, int(tw.passenger_count))
                            rec["capacity"] += max(0, int(tw.passenger_capacity))
            except Exception:
                pass
        return pos_by_id, edge_progress_by_id, fleet_by_line

    def _get_corridors_cached(
        self,
        world: dict[str, Any] | None,
        line_names: dict[int, str],
        station_names: dict[int, str],
        *,
        force_refresh: bool = False,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any], dict[int, dict[str, int]], str | None]:
        now = time.monotonic()
        with self._lock:
            if not force_refresh and self._corridor_cache is not None:
                ts, corridors, stop_visits, summary, fleet_by_line = self._corridor_cache
                if now - ts <= self._corridor_cache_ttl_s:
                    return corridors, stop_visits, summary, fleet_by_line, None
        try:
            frame = self._sample_live(1)
            line_stop_names, line_freq = _extract_world_meta(world)
            pos_by_id, edge_progress_by_id, fleet_by_line = self._read_eta_inputs()
            corridors, stop_visits, summary = _build_corridor_view(
                frame,
                line_names,
                station_names,
                line_stop_names=line_stop_names,
                line_freq=line_freq,
                pos_by_id=pos_by_id,
                edge_progress_by_id=edge_progress_by_id,
            )
        except Exception as exc:
            return [], [], {}, {}, str(exc)
        with self._lock:
            self._corridor_cache = (time.monotonic(), corridors, stop_visits, summary, fleet_by_line)
        return corridors, stop_visits, summary, fleet_by_line, None

    def get_status(self, *, include_corridors: bool = True, force_refresh: bool = False) -> dict[str, Any]:
        world = self._read_world_safe()
        line_names, station_names, rail_lines, groups_catalog = _extract_world_catalog(world)
        raw, err = self._read_raw_status()
        if raw is None:
            return {
                "schema_version": 1,
                "available": False,
                "error": err or "TICKETING_UNAVAILABLE",
                "mode": "OFFLINE",
                "hooks_installed": False,
                "sticky_resident": False,
                "faulted": False,
                "snapshot_ready": False,
                "thread_fuse_ok": False,
                "config": None,
                "ledger": None,
                "stats": None,
                "recent_decisions": [],
                "lines_catalog": rail_lines,
                "station_groups_catalog": groups_catalog,
                "corridors": [],
                "stop_visits": [],
                "corridor_summary": {},
            }

        stats = dict(raw.get("stats") or {})
        batches = int(stats.get("batches") or 0)
        total_ms = float(stats.get("total_hook_ms") or 0.0)
        stats["avg_batch_ms"] = round(total_ms / batches, 6) if batches > 0 else 0.0

        cfg = dict(raw.get("config") or {})
        with self._lock:
            od_count = int(cfg.get("od_allowlist_count") or 0)
            line_count = int(cfg.get("line_allowlist_count") or 0)
            cfg["applied_od_allowlist"] = (
                [list(pair) for pair in self._applied_od_allowlist]
                if od_count == len(self._applied_od_allowlist) else []
            )
            cfg["applied_line_allowlist"] = (
                list(self._applied_line_allowlist)
                if line_count == len(self._applied_line_allowlist) else []
            )

        decisions: list[dict[str, Any]] = []
        for d in raw.get("recent_decisions") or []:
            if not isinstance(d, dict):
                continue
            item = dict(d)
            src_line = int(item.get("src_line") or 0)
            tgt_line = int(item.get("tgt_line") or 0)
            orig_grp = int(item.get("orig_grp") or 0)
            dest_grp = int(item.get("dest_grp") or 0)
            item["src_line_name"] = line_names.get(src_line, f"L{src_line}") if src_line else ""
            item["tgt_line_name"] = line_names.get(tgt_line, f"L{tgt_line}") if tgt_line else ""
            item["orig_name"] = station_names.get(orig_grp, f"SG#{orig_grp}") if orig_grp else ""
            item["dest_name"] = station_names.get(dest_grp, f"SG#{dest_grp}") if dest_grp else ""
            c1 = item.get("c1")
            c2 = item.get("c2")
            if isinstance(c1, (int, float)) and isinstance(c2, (int, float)) and c1 > 0:
                item["cost_ratio"] = round(float(c2) / float(c1), 4)
                item["cost_delta"] = round(float(c2) - float(c1), 2)
            else:
                item["cost_ratio"] = None
                item["cost_delta"] = None
            decisions.append(item)
        decisions.reverse()  # Newest first for UI and MCP inspection.

        corridors: list[dict[str, Any]] = []
        stop_visits: list[dict[str, Any]] = []
        corridor_summary: dict[str, Any] = {}
        fleet_by_line: dict[int, dict[str, int]] = {}
        corridor_error: str | None = None
        if include_corridors:
            corridors, stop_visits, corridor_summary, fleet_by_line, corridor_error = self._get_corridors_cached(
                world, line_names, station_names, force_refresh=force_refresh,
            )
            if stop_visits:
                controlled_ids = {int(s["line_id"]) for s in stop_visits if s.get("line_id")}
                if controlled_ids:
                    rail_lines = [ln for ln in rail_lines if ln["line_id"] in controlled_ids] or rail_lines
                    controlled_groups = {
                        int(c["origin_group_id"]) for c in corridors if c.get("origin_group_id")
                    } | {
                        int(c["dest_group_id"]) for c in corridors if c.get("dest_group_id")
                    }
                    if controlled_groups:
                        groups_catalog = [g for g in groups_catalog if g["group_id"] in controlled_groups] or groups_catalog
            for ln in rail_lines:
                fl = fleet_by_line.get(ln["line_id"]) or {"trains": 0, "load": 0, "capacity": 0}
                ln["trains"] = fl["trains"]
                ln["load"] = fl["load"]
                ln["capacity"] = fl["capacity"]

        result: dict[str, Any] = {
            "schema_version": int(raw.get("schema_version") or 1),
            "available": True,
            "error": None,
            "session_id": raw.get("session_id"),
            "generated_at": raw.get("generated_at"),
            "sample_sequence": raw.get("sample_sequence"),
            "game_time": raw.get("game_time"),
            "mode": raw.get("mode"),
            "hooks_installed": bool(raw.get("hooks_installed")),
            "sticky_resident": bool(raw.get("sticky_resident")),
            "faulted": bool(raw.get("faulted")),
            "install_status": raw.get("install_status"),
            "snapshot_ready": bool(raw.get("snapshot_ready")),
            "thread_fuse_ok": bool(raw.get("thread_fuse_ok")),
            "thread_fuse_reason": raw.get("thread_fuse_reason"),
            "config": cfg,
            "ledger": dict(raw.get("ledger") or {}),
            "stats": stats,
            "recent_decisions": decisions,
            "lines_catalog": rail_lines,
            "station_groups_catalog": groups_catalog,
        }
        if include_corridors:
            result["corridors"] = corridors
            result["stop_visits"] = stop_visits
            result["corridor_summary"] = corridor_summary
            if corridor_error:
                result["corridor_error"] = corridor_error
        return result

    def get_corridors(
        self,
        *,
        line_id: int | None = None,
        only_congested: bool = False,
        only_parallel: bool = False,
        limit: int = 100,
    ) -> dict[str, Any]:
        if line_id is not None and (type(line_id) is not int or line_id <= 0):
            raise ValueError("line_id must be a positive integer")
        if type(only_congested) is not bool or type(only_parallel) is not bool:
            raise ValueError("only_congested and only_parallel must be booleans")
        if type(limit) is not int or not (1 <= limit <= 500):
            raise ValueError("limit must be an integer in 1..500")

        world = self._read_world_safe()
        line_names, station_names, rail_lines, _ = _extract_world_catalog(world)
        corridors, stop_visits, summary, _, err = self._get_corridors_cached(
            world, line_names, station_names, force_refresh=True,
        )
        if err and not corridors and not stop_visits:
            raise RuntimeError(f"TICKETING_CORRIDORS_UNAVAILABLE: {err}")

        filtered_corridors = corridors
        filtered_stops = stop_visits
        if line_id is not None:
            filtered_corridors = [c for c in filtered_corridors if c["line_id"] == line_id]
            filtered_stops = [s for s in filtered_stops if s["line_id"] == line_id]
        if only_congested:
            filtered_corridors = [c for c in filtered_corridors if c["congested"]]
        if only_parallel:
            filtered_corridors = [c for c in filtered_corridors if c["has_parallel"]]

        return {
            "schema_version": 1,
            "summary": summary,
            "controlled_lines_count": len(rail_lines),
            "total_corridors": len(filtered_corridors),
            "corridors": filtered_corridors[:limit],
            "hot_stop_visits": [s for s in filtered_stops if (s["waiting"] or 0) > 0 or s["net_free"] == 0][:limit],
        }

    def configure(
        self,
        *,
        mode: str,
        max_cost_ratio: float | None = None,
        max_cost_delta: float | None = None,
        mode_margin: float | None = None,
        safety_margin: int | None = None,
        pending_ttl_ms: int | None = None,
        od_allowlist: list[Any] | None = None,
        line_allowlist: list[int] | None = None,
        reset_stats: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        if not isinstance(mode, str) or mode.strip().lower() not in VALID_MODES:
            raise ValueError(f"mode must be one of {VALID_MODES}")
        norm_mode = mode.strip().lower()
        if type(reset_stats) is not bool:
            raise ValueError("reset_stats must be a boolean")
        if type(dry_run) is not bool:
            raise ValueError("dry_run must be a boolean")

        # Fill omitted parameters from current live config so toggling mode preserves tuned params.
        current_raw, _ = self._read_raw_status()
        cur_cfg = (current_raw or {}).get("config") or {}

        k = DEFAULT_MAX_COST_RATIO if max_cost_ratio is None else max_cost_ratio
        if max_cost_ratio is None and isinstance(cur_cfg.get("max_cost_ratio"), (int, float)):
            k = float(cur_cfg["max_cost_ratio"])
        dmax = DEFAULT_MAX_COST_DELTA if max_cost_delta is None else max_cost_delta
        if max_cost_delta is None and isinstance(cur_cfg.get("max_cost_delta"), (int, float)):
            dmax = float(cur_cfg["max_cost_delta"])
        eps = DEFAULT_MODE_MARGIN if mode_margin is None else mode_margin
        if mode_margin is None and isinstance(cur_cfg.get("mode_margin"), (int, float)):
            eps = float(cur_cfg["mode_margin"])
        safety = DEFAULT_SAFETY_MARGIN if safety_margin is None else safety_margin
        if safety_margin is None and isinstance(cur_cfg.get("safety_margin"), int):
            safety = int(cur_cfg["safety_margin"])
        ttl = DEFAULT_PENDING_TTL_MS if pending_ttl_ms is None else pending_ttl_ms
        if pending_ttl_ms is None and isinstance(cur_cfg.get("pending_ttl_ms"), int):
            ttl = int(cur_cfg["pending_ttl_ms"])

        if type(k) not in (int, float) or not math.isfinite(k) or not (1.0 <= float(k) <= 10.0):
            raise ValueError("max_cost_ratio must be finite in [1.0, 10.0]")
        if type(dmax) not in (int, float) or not math.isfinite(dmax) or not (0.0 <= float(dmax) <= 100000.0):
            raise ValueError("max_cost_delta must be finite in [0.0, 100000.0]")
        if type(eps) not in (int, float) or not math.isfinite(eps) or not (0.0 <= float(eps) <= 10000.0):
            raise ValueError("mode_margin must be finite in [0.0, 10000.0]")
        if type(safety) is not int or not (0 <= safety <= 500):
            raise ValueError("safety_margin must be an integer in [0, 500]")
        if type(ttl) is not int or not (5000 <= ttl <= 3_600_000):
            raise ValueError("pending_ttl_ms must be an integer in [5000, 3600000]")

        parsed_od: list[tuple[int, int]] = []
        if od_allowlist is not None:
            if not isinstance(od_allowlist, list) or len(od_allowlist) > MAX_ALLOWLIST_ENTRIES:
                raise ValueError(f"od_allowlist must be a list of at most {MAX_ALLOWLIST_ENTRIES} pairs")
            for pair in od_allowlist:
                if isinstance(pair, dict):
                    orig = pair.get("origin_group_id")
                    dest = pair.get("dest_group_id")
                elif isinstance(pair, (list, tuple)) and len(pair) == 2:
                    orig, dest = pair[0], pair[1]
                else:
                    raise ValueError("each od_allowlist entry must be [origin_group_id, dest_group_id] or object")
                if type(orig) is not int or type(dest) is not int or orig <= 0 or dest <= 0 or orig == dest:
                    raise ValueError("od_allowlist origin_group_id and dest_group_id must be distinct positive integers")
                parsed_od.append((orig, dest))
        else:
            with self._lock:
                parsed_od = [(int(a), int(b)) for a, b in self._applied_od_allowlist]

        parsed_lines: list[int] = []
        if line_allowlist is not None:
            if not isinstance(line_allowlist, list) or len(line_allowlist) > MAX_ALLOWLIST_ENTRIES:
                raise ValueError(f"line_allowlist must be a list of at most {MAX_ALLOWLIST_ENTRIES} line IDs")
            for lid in line_allowlist:
                if type(lid) is not int or lid <= 0:
                    raise ValueError("line_allowlist entries must be positive integers")
                parsed_lines.append(lid)
        else:
            with self._lock:
                parsed_lines = list(self._applied_line_allowlist)

        validated = {
            "mode": norm_mode.upper(),
            "max_cost_ratio": round(float(k), 4),
            "max_cost_delta": round(float(dmax), 2),
            "mode_margin": round(float(eps), 4),
            "safety_margin": int(safety),
            "pending_ttl_ms": int(ttl),
            "od_allowlist": [[a, b] for a, b in parsed_od],
            "line_allowlist": list(parsed_lines),
            "reset_stats": reset_stats,
        }

        payload = ipc.pack_ticketing_config(
            norm_mode,
            max_cost_ratio=float(k),
            max_cost_delta=float(dmax),
            mode_margin=float(eps),
            safety_margin=int(safety),
            pending_ttl_ms=int(ttl),
            od_allowlist=parsed_od,
            line_allowlist=parsed_lines,
            reset_stats=reset_stats,
        )

        if dry_run:
            return {
                "schema_version": 1,
                "ok": True,
                "dry_run": True,
                "validated_config": validated,
                "payload_bytes": len(payload),
            }

        reply = self._send_command(ipc.CMD_SET_TICKETING_CONFIG, payload)
        if not isinstance(reply, dict) or reply.get("result") != 0:
            detail = reply.get("detail") if isinstance(reply, dict) else str(reply)
            raise RuntimeError(f"TICKETING_CONFIG_REJECTED: {detail}")

        with self._lock:
            self._applied_od_allowlist = [[a, b] for a, b in parsed_od]
            self._applied_line_allowlist = list(parsed_lines)
            self._corridor_cache = None

        return {
            "schema_version": 1,
            "ok": True,
            "dry_run": False,
            "command": "SET_TICKETING_CONFIG",
            "validated_config": validated,
            "reply": reply,
            "status": self.get_status(include_corridors=False),
        }

    def reset_stats(self) -> dict[str, Any]:
        raw, err = self._read_raw_status()
        if raw is None:
            raise RuntimeError(f"TICKETING_UNAVAILABLE: {err}")
        cur_mode = str(raw.get("mode") or "shadow").lower()
        if cur_mode not in VALID_MODES:
            cur_mode = "shadow"
        return self.configure(mode=cur_mode, reset_stats=True)

    def call(self, tool_name: str, arguments: Any) -> dict[str, Any]:
        if not isinstance(arguments, dict):
            raise ValueError("arguments must be an object")
        if tool_name == "get_passenger_ticketing_status":
            unknown = set(arguments) - {"include_corridors"}
            if unknown:
                raise ValueError(f"unexpected arguments: {sorted(unknown)}")
            include_corridors = arguments.get("include_corridors", True)
            if type(include_corridors) is not bool:
                raise ValueError("include_corridors must be a boolean")
            return self.get_status(include_corridors=include_corridors)
        if tool_name == "get_passenger_ticketing_corridors":
            unknown = set(arguments) - {"line_id", "only_congested", "only_parallel", "limit"}
            if unknown:
                raise ValueError(f"unexpected arguments: {sorted(unknown)}")
            return self.get_corridors(
                line_id=arguments.get("line_id"),
                only_congested=arguments.get("only_congested", False),
                only_parallel=arguments.get("only_parallel", False),
                limit=arguments.get("limit", 100),
            )
        if tool_name == "configure_passenger_ticketing":
            allowed = {
                "mode", "max_cost_ratio", "max_cost_delta", "mode_margin",
                "safety_margin", "pending_ttl_ms", "od_allowlist", "line_allowlist",
                "reset_stats", "dry_run",
            }
            unknown = set(arguments) - allowed
            if unknown:
                raise ValueError(f"unexpected arguments: {sorted(unknown)}")
            if "mode" not in arguments:
                raise ValueError("mode is required")
            return self.configure(
                mode=arguments["mode"],
                max_cost_ratio=arguments.get("max_cost_ratio"),
                max_cost_delta=arguments.get("max_cost_delta"),
                mode_margin=arguments.get("mode_margin"),
                safety_margin=arguments.get("safety_margin"),
                pending_ttl_ms=arguments.get("pending_ttl_ms"),
                od_allowlist=arguments.get("od_allowlist"),
                line_allowlist=arguments.get("line_allowlist"),
                reset_stats=arguments.get("reset_stats", False),
                dry_run=arguments.get("dry_run", False),
            )
        raise ValueError(f"unknown ticketing tool: {tool_name}")
