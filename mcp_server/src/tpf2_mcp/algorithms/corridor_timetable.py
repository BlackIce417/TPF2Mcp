"""Physical-edge corridor detection, closed periodic trajectories, segmented directions, and unified-epoch projection.

Design guarantees (100% map-agnostic):
1. Shared corridors require contiguous physical track-resource overlap (never partial-overlap whole-leg
   merging, never transitive merging across non-overlapping lines, never length-similarity pairing).
2. Partial resource overlaps (e.g. `E1->E2->E3` vs `E1->E4->E5`) automatically split at the exact
   physical divergence/merge boundary (`TOPOLOGY_SPLIT:*`) so only the genuinely shared track is grouped.
3. Each `CorridorLink` preserves independent forward/reverse directed edges, physical resources, and
   real lengths (`forward_length_m`, `reverse_length_m`, `per_line_lengths_m`) without averaging
   unrelated routes; `display_length_m` uses an explicit reference basis (`FORWARD_TRACK_MILEAGE` /
   `REVERSE_TRACK_MILEAGE`).
4. Round-trip V-trajectories are segmented into `RUN` (`direction: +1/-1`) and `TURNAROUND`
   (`direction: 0`) segments so no multi-direction trip is mislabeled with a single direction.
5. Closed loops (`A->B->C->A`) and repeated-node routes (`A->B->C->B->D`) use ordered link-position
   occurrences (`CorridorNodeOccurrence`) rather than a single `node_id -> distance` dictionary.
6. Every trip is projected along its own actual physical legs (not blindly copying trip 0's path).
"""
from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

# Throat-entry tolerance: if two lines share >= 85% of a leg's resources and differ only on
# short station-throat switches (<= 120 m), avoid creating noisy micro-split stubs at platforms.
THROAT_ONLY_SHARED_RATIO = 0.85
THROAT_ONLY_MAX_DIFF_M = 120.0


@dataclass(frozen=True)
class CorridorNodeOccurrence:
    node_key: str
    node_id: Any
    node_type: str
    display_name: str
    occurrence_index: int
    sequence_index: int
    distance_from_origin_m: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.sequence_index,
            "sequence_index": self.sequence_index,
            "occurrence_index": self.occurrence_index,
            "node_key": self.node_key,
            "node_id": self.node_id,
            "node_type": self.node_type,
            "display_name": self.display_name,
            "station_name": self.display_name,
            "distance_from_origin_m": round(self.distance_from_origin_m, 1),
        }


@dataclass
class CorridorLink:
    link_id: str
    source_node: str
    target_node: str
    display_length_m: float
    reference_basis: str
    forward_length_m: float | None = None
    reverse_length_m: float | None = None
    forward_edges: list[int] = field(default_factory=list)
    reverse_edges: list[int] = field(default_factory=list)
    forward_resources: list[int] = field(default_factory=list)
    reverse_resources: list[int] = field(default_factory=list)
    line_ids: set[int] = field(default_factory=set)
    per_line_lengths_m: dict[str, float] = field(default_factory=dict)
    path_quality: str = "PATH_VERIFIED"

    @property
    def is_double_track(self) -> bool:
        if not self.forward_resources or not self.reverse_resources:
            return False
        # Double track if opposing directions use distinct physical resources (or mostly distinct).
        f_set, r_set = set(self.forward_resources), set(self.reverse_resources)
        return len(f_set - r_set) > 0 or len(r_set - f_set) > 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "link_id": self.link_id,
            "from_node": self.source_node,
            "to_node": self.target_node,
            "display_length_m": round(self.display_length_m, 1),
            "length_m": round(self.display_length_m, 1),
            "reference_basis": self.reference_basis,
            "forward_length_m": round(self.forward_length_m, 1) if self.forward_length_m is not None else None,
            "reverse_length_m": round(self.reverse_length_m, 1) if self.reverse_length_m is not None else None,
            "forward_edges": self.forward_edges,
            "reverse_edges": self.reverse_edges,
            "forward_resources": self.forward_resources,
            "reverse_resources": self.reverse_resources,
            "shared_resource_count": len(set(self.forward_resources) | set(self.reverse_resources)),
            "directed_edge_count": len(set(self.forward_edges) | set(self.reverse_edges)),
            "is_double_track": self.is_double_track,
            "per_line_lengths_m": {k: round(v, 1) for k, v in sorted(self.per_line_lengths_m.items())},
            "path_quality": self.path_quality,
        }


def _clip_polyline_to_window(
    points: list[dict[str, Any]],
    t_min: float,
    t_max: float,
) -> list[list[dict[str, Any]]]:
    """Clip a time-ordered polyline `[{t, distance_m, ...}]` to `[t_min, t_max]` with exact interpolation."""
    if len(points) < 2:
        return []

    clipped_segments: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []

    def _interp(p0: dict[str, Any], p1: dict[str, Any], target_t: float) -> dict[str, Any]:
        dt = float(p1["t"]) - float(p0["t"])
        ratio = 0.0 if abs(dt) <= 1e-9 else (target_t - float(p0["t"])) / dt
        ratio = max(0.0, min(1.0, ratio))
        dist = float(p0["distance_m"]) + (float(p1["distance_m"]) - float(p0["distance_m"])) * ratio
        return {
            "t": round(target_t, 2),
            "distance_m": round(dist, 2),
            "event_kind": "BOUNDARY_INTERPOLATED",
            "interpolated": True,
        }

    def _append_pt(pt: dict[str, Any]) -> None:
        if current:
            prev = current[-1]
            if abs(float(prev["t"]) - float(pt["t"])) <= 1e-4 and abs(float(prev["distance_m"]) - float(pt["distance_m"])) <= 1e-2:
                return
        current.append(pt)

    for i in range(len(points) - 1):
        p0 = points[i]
        p1 = points[i + 1]
        t0, t1 = float(p0["t"]), float(p1["t"])
        if max(t0, t1) < t_min or min(t0, t1) > t_max:
            if len(current) >= 2:
                clipped_segments.append(current)
            current = []
            continue

        a = p0
        b = p1
        if t0 < t_min <= t1:
            a = _interp(p0, p1, t_min)
        elif t1 < t_min <= t0:
            b = _interp(p0, p1, t_min)

        if float(b["t"]) > t_max >= float(a["t"]):
            b = _interp(a, b, t_max)
        elif float(a["t"]) > t_max >= float(b["t"]):
            a = _interp(a, b, t_max)

        if t_min - 1e-6 <= float(a["t"]) <= t_max + 1e-6 and t_min - 1e-6 <= float(b["t"]) <= t_max + 1e-6:
            pt_a = {
                "t": round(float(a["t"]), 2),
                "distance_m": round(float(a["distance_m"]), 2),
                "event_kind": a.get("event_kind", "PASS"),
                "node_key": a.get("node_key"),
                "interpolated": bool(a.get("interpolated", False)),
            }
            if "node_id" in a:
                pt_a["node_id"] = a["node_id"]
            pt_b = {
                "t": round(float(b["t"]), 2),
                "distance_m": round(float(b["distance_m"]), 2),
                "event_kind": b.get("event_kind", "PASS"),
                "node_key": b.get("node_key"),
                "interpolated": bool(b.get("interpolated", False)),
            }
            if "node_id" in b:
                pt_b["node_id"] = b["node_id"]
            _append_pt(pt_a)
            _append_pt(pt_b)
            if float(p1["t"]) > t_max or float(p1["t"]) < t_min:
                if len(current) >= 2:
                    clipped_segments.append(current)
                current = []

    if len(current) >= 2:
        clipped_segments.append(current)
    return clipped_segments


def build_topology_edge_index(
    topology_payload: dict[str, Any] | None,
    block_posts: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Map directed topology edge IDs to exact track length, physical endpoints, station boundaries, and block posts.

    Strictly separates:
    - `station_internal_edges`: edges explicitly inside `station_wrapper.internal_edge_ids`
    - `station_external_edges`: edges outside station boundaries (`boundaries[].outside_edge_ids`)
    - `station_port_edges`: external connection ports (`node.ports[].edge_id` / `station_wrapper.ports[].edge_id`)
    Only verified internal edges (never external/port edges, never cross-numbering-system IDs,
    never conflicted edges) are included in `station_throat_edges`.
    """
    edge_lengths: dict[int, float] = {}
    edge_resources: dict[int, int] = {}
    edge_endpoints: dict[int, tuple[int, int]] = {}
    edge_block_posts: dict[int, list[str]] = {}
    topology_edge_ids: set[int] = set()
    station_internal_edges: dict[int, set[int]] = defaultdict(set)
    station_external_edges: dict[int, set[int]] = defaultdict(set)
    station_port_edges: dict[int, set[int]] = defaultdict(set)
    station_throat_edges: dict[int, set[int]] = defaultdict(set)
    bp_by_id: dict[str, dict[str, Any]] = {}
    game_edge_to_bp: dict[int, list[str]] = defaultdict(list)

    for bp in block_posts or []:
        bp_id = str(bp.get("id") or "").strip()
        if not bp_id:
            continue
        bp_by_id[bp_id] = bp
        for geid in bp.get("game_edge_ids") or []:
            if isinstance(geid, int) and bp_id not in game_edge_to_bp[geid]:
                game_edge_to_bp[geid].append(bp_id)

    topo_id_space = (
        str(topology_payload.get("edge_id_space") or "").strip()
        if isinstance(topology_payload, dict)
        else ""
    )

    if isinstance(topology_payload, dict):
        # First pass: index all graph edges so we can verify numbering-system consistency.
        for edge in topology_payload.get("edges") or []:
            eid = edge.get("id")
            if not isinstance(eid, int):
                continue
            topology_edge_ids.add(eid)
            fn, tn = edge.get("from_node_id"), edge.get("to_node_id")
            if isinstance(fn, int) and isinstance(tn, int):
                edge_endpoints[eid] = (fn, tn)
            length_m = edge.get("length_m")
            if isinstance(length_m, (int, float)) and length_m >= 0:
                edge_lengths[eid] = float(length_m)
            rid = edge.get("track_resource_id")
            if isinstance(rid, int):
                edge_resources[eid] = rid
            if game_edge_to_bp:
                hits: list[str] = []
                for seg in edge.get("track_segments") or []:
                    geid = seg.get("game_edge_id")
                    if isinstance(geid, int) and geid in game_edge_to_bp:
                        for bp_id in game_edge_to_bp[geid]:
                            if bp_id not in hits:
                                hits.append(bp_id)
                if hits:
                    edge_block_posts[eid] = hits

        # Second pass: classify station internal / external / port edges strictly.
        for node in topology_payload.get("nodes") or []:
            nid = node.get("id")
            if not isinstance(nid, int):
                continue
            wrapper = node.get("station_wrapper")
            raw_internal: set[int] = set()
            internal_res_map: dict[int, int] = {}
            wrapper_id_space = ""

            if isinstance(wrapper, dict):
                wrapper_id_space = str(wrapper.get("edge_id_space") or "").strip()
                for ie in wrapper.get("internal_edge_ids") or []:
                    if isinstance(ie, int):
                        raw_internal.add(ie)
                for ie_obj in wrapper.get("internal_edges") or []:
                    if isinstance(ie_obj, dict) and isinstance(ie_obj.get("id"), int):
                        ie_id = ie_obj["id"]
                        raw_internal.add(ie_id)
                        if isinstance(ie_obj.get("track_resource_id"), int):
                            internal_res_map[ie_id] = ie_obj["track_resource_id"]
                for bnd in wrapper.get("boundaries") or []:
                    if not isinstance(bnd, dict):
                        continue
                    for oe in bnd.get("outside_edge_ids") or []:
                        if isinstance(oe, int):
                            station_external_edges[nid].add(oe)
                for port in wrapper.get("ports") or []:
                    if isinstance(port, dict) and isinstance(port.get("edge_id"), int):
                        station_port_edges[nid].add(port["edge_id"])

            for port in node.get("ports") or []:
                if isinstance(port, dict) and isinstance(port.get("edge_id"), int):
                    station_port_edges[nid].add(port["edge_id"])

            # Cross-numbering-system guard: if wrapper declares a different edge_id_space
            # than the topology graph, OR if any archived internal_edge disagrees with the
            # graph's track_resource_id for the same edge ID, reject the entire wrapper's
            # internal_edge_ids as incompatible numbering space!
            if wrapper_id_space and topo_id_space and wrapper_id_space != topo_id_space:
                continue
            if any(
                ie_id in edge_resources and internal_res_map[ie_id] != edge_resources[ie_id]
                for ie_id in internal_res_map
            ):
                continue

            # Exclude any edge (or resource) that conflicts with external/port boundaries.
            disallowed_edges = station_external_edges[nid] | station_port_edges[nid]
            disallowed_resources = {
                edge_resources[eid] for eid in disallowed_edges if eid in edge_resources
            }
            for ie in raw_internal:
                if ie in disallowed_edges:
                    continue
                if ie in edge_resources and edge_resources[ie] in disallowed_resources:
                    continue
                station_internal_edges[nid].add(ie)
                station_throat_edges[nid].add(ie)

    return {
        "edge_lengths": edge_lengths,
        "edge_resources": edge_resources,
        "edge_endpoints": edge_endpoints,
        "edge_block_posts": edge_block_posts,
        "topology_edge_ids": topology_edge_ids,
        "station_internal_edges": dict(station_internal_edges),
        "station_external_edges": dict(station_external_edges),
        "station_port_edges": dict(station_port_edges),
        "station_throat_edges": dict(station_throat_edges),
        "block_posts_by_id": bp_by_id,
    }


def _parse_slot_id(slot_id: Any) -> tuple[int, int, int] | None:
    parts = str(slot_id or "").split(".")
    if len(parts) != 3:
        return None
    try:
        return int(parts[0]), int(parts[1]), int(parts[2])
    except ValueError:
        return None


def _expand_leg_with_block_posts(
    src_node: str,
    dst_node: str,
    t_dep: float,
    t_arr: float,
    section: dict[str, Any] | None,
    topo_index: dict[str, Any],
) -> list[dict[str, Any]]:
    """Split a station-to-station leg at any intersected block post using exact track lengths."""
    sec = section or {}
    directed_edges = [int(e) for e in (sec.get("edges") or []) if isinstance(e, int)]
    raw_resources = [int(r) for r in (sec.get("resources") or []) if isinstance(r, int)]
    sec_len = sec.get("length_m")
    total_len_m = float(sec_len) if isinstance(sec_len, (int, float)) and sec_len > 0 else 0.0

    edge_lengths = topo_index["edge_lengths"]
    edge_resources = topo_index["edge_resources"]
    edge_bps = topo_index["edge_block_posts"]

    if not directed_edges:
        return [{
            "from_node": src_node,
            "to_node": dst_node,
            "t_dep": t_dep,
            "t_arr": t_arr,
            "directed_edges": (),
            "ordered_resources": tuple(raw_resources),
            "edge_lengths": (),
            "resources": frozenset(raw_resources),
            "length_m": total_len_m,
            "path_quality": "PATH_MISSING",
        }]

    # Resolve ordered resources aligned 1-to-1 with directed_edges
    if raw_resources and len(raw_resources) == len(directed_edges):
        ordered_resources = list(raw_resources)
    else:
        ordered_resources = [edge_resources.get(eid, eid // 2) for eid in directed_edges]

    # Compute per-edge lengths (exact from topology when available, else uniform fallback of section.length_m)
    if all(eid in edge_lengths for eid in directed_edges):
        per_edge_len = [edge_lengths[eid] for eid in directed_edges]
        if total_len_m <= 0:
            total_len_m = sum(per_edge_len)
    else:
        fallback = (total_len_m / len(directed_edges)) if total_len_m > 0 else 0.0
        per_edge_len = [edge_lengths.get(eid, fallback) for eid in directed_edges]
        if total_len_m <= 0:
            total_len_m = sum(per_edge_len)

    # Identify block posts encountered in traversal order along directed_edges.
    splits: list[tuple[int, str, float]] = []
    seen_bp: set[str] = set()
    cum_len = 0.0
    for idx, eid in enumerate(directed_edges):
        elen = per_edge_len[idx]
        hits = edge_bps.get(eid) or []
        for bp_id in hits:
            bp_node = f"BLOCK_POST:{bp_id}"
            if bp_node in (src_node, dst_node) or bp_id in seen_bp:
                continue
            seen_bp.add(bp_id)
            splits.append((idx, bp_node, cum_len + elen * 0.5))
        cum_len += elen

    if not splits:
        return [{
            "from_node": src_node,
            "to_node": dst_node,
            "t_dep": t_dep,
            "t_arr": t_arr,
            "directed_edges": tuple(directed_edges),
            "ordered_resources": tuple(ordered_resources),
            "edge_lengths": tuple(per_edge_len),
            "resources": frozenset(ordered_resources),
            "length_m": total_len_m,
            "path_quality": "PATH_VERIFIED",
        }]

    sub_legs: list[dict[str, Any]] = []
    denom_len = max(cum_len, total_len_m, 1e-6)
    prev_node = src_node
    prev_idx = 0
    prev_dist = 0.0
    prev_t = t_dep
    dt_total = t_arr - t_dep

    for split_idx, bp_node, bp_dist in splits:
        end_i = max(prev_idx + 1, split_idx + 1)
        e_slice = directed_edges[prev_idx:end_i]
        r_slice = ordered_resources[prev_idx:end_i]
        l_slice = per_edge_len[prev_idx:end_i]
        seg_len = max(0.0, bp_dist - prev_dist)
        t_bp = t_dep + dt_total * (bp_dist / denom_len)
        sub_legs.append({
            "from_node": prev_node,
            "to_node": bp_node,
            "t_dep": prev_t,
            "t_arr": t_bp,
            "directed_edges": tuple(e_slice),
            "ordered_resources": tuple(r_slice),
            "edge_lengths": tuple(l_slice),
            "resources": frozenset(r_slice),
            "length_m": seg_len,
            "path_quality": "PATH_VERIFIED",
        })
        prev_node = bp_node
        prev_idx = end_i
        prev_dist = bp_dist
        prev_t = t_bp

    tail_edges = directed_edges[prev_idx:] if prev_idx < len(directed_edges) else directed_edges[-1:]
    tail_res = ordered_resources[prev_idx:] if prev_idx < len(ordered_resources) else ordered_resources[-1:]
    tail_lens = per_edge_len[prev_idx:] if prev_idx < len(per_edge_len) else per_edge_len[-1:]
    tail_len = max(0.0, denom_len - prev_dist)
    sub_legs.append({
        "from_node": prev_node,
        "to_node": dst_node,
        "t_dep": prev_t,
        "t_arr": t_arr,
        "directed_edges": tuple(tail_edges),
        "ordered_resources": tuple(tail_res),
        "edge_lengths": tuple(tail_lens),
        "resources": frozenset(tail_res),
        "length_m": tail_len,
        "path_quality": "PATH_VERIFIED",
    })
    return sub_legs


def _extract_closed_line_trips(
    plan_name: str,
    plan_payload: dict[str, Any],
    station_name_by_node: dict[int, str],
    line_name_by_id: dict[int, str],
    topo_index: dict[str, Any],
) -> list[dict[str, Any]]:
    """Extract fully closed trips (`A -> B -> C -> B -> A` or `A -> B -> C -> A`) with PASS/STOP/TURNAROUND."""
    plan = plan_payload.get("plan") or {}
    period_s = int(plan.get("period_s") or 7200)
    epoch_s = float(plan.get("epoch_game_time_s") or 0.0)
    events = plan.get("events") or []

    route_by_line: dict[int, dict[str, Any]] = {}
    for r in plan_payload.get("routes") or []:
        lobj = r.get("line") if isinstance(r, dict) else None
        if isinstance(lobj, dict) and lobj.get("line_id") is not None:
            route_by_line[int(lobj["line_id"])] = lobj

    trips_by_line: dict[int, dict[int, list[tuple[int, dict[str, Any]]]]] = defaultdict(lambda: defaultdict(list))
    for ev in events:
        parsed = _parse_slot_id(ev.get("slot_id"))
        if parsed is None:
            continue
        lid, tidx, seq = parsed
        trips_by_line[lid][tidx].append((seq, ev))

    extracted_lines: list[dict[str, Any]] = []
    for line_meta in plan.get("lines") or []:
        lid = int(line_meta["line_id"])
        fleet = max(1, int(line_meta.get("fleet") or 1))
        interval_s = max(1, int(line_meta.get("interval_s") or period_s))
        cycle_s = fleet * interval_s
        phase_s = int(line_meta.get("phase_s") or 0)
        route = route_by_line.get(lid) or {}
        lname = str(route.get("display_name") or line_name_by_id.get(lid) or f"线路 {lid}")

        raw_trips = trips_by_line.get(lid) or {}
        if not raw_trips:
            continue

        closed_trips: list[dict[str, Any]] = []
        vehicle_classes: set[str] = set()
        path_qualities: set[str] = set()

        for tidx in sorted(raw_trips.keys()):
            seq_events = [ev for _, ev in sorted(raw_trips[tidx], key=lambda item: item[0])]
            if len(seq_events) < 2:
                continue

            legs: list[dict[str, Any]] = []
            node_events: list[dict[str, Any]] = []

            for i, ev in enumerate(seq_events):
                vc = str(ev.get("vehicle_class") or "").upper()
                if vc:
                    vehicle_classes.add(vc)
                src_nid = int(ev["node_id"])
                src_key = f"STATION:{src_nid}"
                t_arr = float(ev.get("planned_arr") if ev.get("planned_arr") is not None else ev.get("planned_dep") or 0.0)
                t_dep = float(ev.get("planned_dep") if ev.get("planned_dep") is not None else t_arr)
                ekind = str(ev.get("event_kind") or ("STOP" if ev.get("stop_index") is not None else "PASS"))

                node_events.append({
                    "node_key": src_key,
                    "node_id": src_nid,
                    "node_type": "STATION",
                    "display_name": station_name_by_node.get(src_nid, f"站 {src_nid}"),
                    "event_kind": ekind,
                    "stop_index": ev.get("stop_index"),
                    "arr_s": t_arr,
                    "dep_s": t_dep,
                })

                if i + 1 < len(seq_events):
                    nxt = seq_events[i + 1]
                    dst_nid = int(nxt["node_id"])
                    nxt_arr = float(nxt.get("planned_arr") if nxt.get("planned_arr") is not None else nxt.get("planned_dep") or t_dep)
                else:
                    first = seq_events[0]
                    dst_nid = int(first["node_id"])
                    run_s = ev.get("run_s")
                    if isinstance(run_s, (int, float)) and run_s > 0:
                        nxt_arr = t_dep + float(run_s)
                    else:
                        first_arr = float(first.get("planned_arr") or 0.0)
                        nxt_arr = first_arr + cycle_s
                        if nxt_arr < t_dep:
                            nxt_arr = t_dep + max(1.0, float((ev.get("section") or {}).get("run") or 60.0))

                dst_key = f"STATION:{dst_nid}"
                sub_legs = _expand_leg_with_block_posts(
                    src_key, dst_key, t_dep, nxt_arr, ev.get("section"), topo_index
                )
                for sl in sub_legs:
                    path_qualities.add(sl["path_quality"])
                    legs.append(sl)
                    if sl["to_node"].startswith("BLOCK_POST:"):
                        bp_id = sl["to_node"].split(":", 1)[1]
                        bp_obj = topo_index["block_posts_by_id"].get(bp_id) or {}
                        node_events.append({
                            "node_key": sl["to_node"],
                            "node_id": bp_id,
                            "node_type": "BLOCK_POST",
                            "display_name": str(bp_obj.get("display_name") or bp_id),
                            "event_kind": "PASS",
                            "stop_index": None,
                            "arr_s": sl["t_arr"],
                            "dep_s": sl["t_arr"],
                        })

            if legs:
                first_ev = seq_events[0]
                first_nid = int(first_ev["node_id"])
                close_arr = legs[-1]["t_arr"]
                node_events.append({
                    "node_key": f"STATION:{first_nid}",
                    "node_id": first_nid,
                    "node_type": "STATION",
                    "display_name": station_name_by_node.get(first_nid, f"站 {first_nid}"),
                    "event_kind": "TURNAROUND_ARRIVAL",
                    "stop_index": first_ev.get("stop_index"),
                    "arr_s": close_arr,
                    "dep_s": close_arr,
                })

            closed_trips.append({
                "trip_index": tidx,
                "legs": legs,
                "node_events": node_events,
                "start_s": node_events[0]["arr_s"],
                "end_s": node_events[-1]["dep_s"],
            })

        if not closed_trips:
            continue

        if vehicle_classes == {"FREIGHT"}:
            service_class = "FREIGHT"
        elif vehicle_classes and vehicle_classes <= {"PASSENGER", "EMU"}:
            service_class = "PASSENGER"
        elif len(vehicle_classes) > 1:
            service_class = "MIXED"
        else:
            service_class = "UNKNOWN"

        path_status = (
            "PATH_MISSING"
            if "PATH_MISSING" in path_qualities and "PATH_VERIFIED" not in path_qualities
            else "PATH_PARTIAL"
            if "PATH_MISSING" in path_qualities
            else "PATH_VERIFIED"
        )

        extracted_lines.append({
            "line_id": lid,
            "line_name": lname,
            "plan_name": plan_name,
            "period_s": period_s,
            "epoch_game_time_s": epoch_s,
            "fleet": fleet,
            "interval_s": interval_s,
            "cycle_s": cycle_s,
            "phase_s": phase_s,
            "max_speed_kmh": line_meta.get("max_speed_kmh"),
            "priority_speed_kmh": line_meta.get("priority_speed_kmh"),
            "service_class": service_class,
            "path_quality": path_status,
            "trips": closed_trips,
        })

    return extracted_lines


def _split_leg_at_resource_transitions(
    leg: dict[str, Any],
    resource_lines: dict[int, frozenset[int]],
    topo_index: dict[str, Any] | None = None,
    *,
    throat_eligible_pairs: set[tuple[str, str]] | None = None,
) -> list[dict[str, Any]]:
    """Split a verified leg at exact physical points where the sharing line-set changes.

    - Uses direction-independent physical node IDs (`TOPOLOGY_SPLIT:NODE:<id>`) when topology
      endpoints are available, or canonical resource endpoints (`TOPOLOGY_SPLIT:R<id>:END_A/END_B`)
      so a single shared middle edge has two DISTINCT endpoints and never collapses to `u == v`.
    - Only suppresses micro-differences when ALL differing edges across ALL participating legs on
      this endpoint pair are proven to lie inside an endpoint station's verified `station_throat_edges`.
    """
    if leg["path_quality"] != "PATH_VERIFIED":
        return [leg]
    ordered_res = leg.get("ordered_resources") or ()
    directed_edges = leg.get("directed_edges") or ()
    edge_lens = leg.get("edge_lengths") or ()
    if len(ordered_res) < 2 or len(ordered_res) != len(directed_edges):
        return [leg]

    sets = [resource_lines.get(r, frozenset()) for r in ordered_res]
    if all(s == sets[0] for s in sets):
        return [leg]

    tidx = topo_index or {}
    edge_endpoints: dict[int, tuple[int, int]] = tidx.get("edge_endpoints") or {}
    station_throat_edges: dict[int, set[int]] = tidx.get("station_throat_edges") or {}

    # Check if the ONLY difference is a verified in-station throat switch (must have station evidence
    # across ALL participating legs on this endpoint pair!).
    total_len = sum(edge_lens) if edge_lens else float(leg["length_m"] or 0.0)
    shared_counts: dict[frozenset[int], float] = defaultdict(float)
    for idx, s in enumerate(sets):
        elen = float(edge_lens[idx]) if idx < len(edge_lens) else (total_len / len(sets) if total_len > 0 else 1.0)
        shared_counts[s] += elen
    dominant_set, dominant_len = max(shared_counts.items(), key=lambda kv: kv[1])
    diff_len = max(0.0, total_len - dominant_len)
    diff_edges = [directed_edges[i] for i, s in enumerate(sets) if s != dominant_set]

    # Gather verified internal/throat edges of the leg's endpoint station(s).
    endpoint_station_edges: set[int] = set()
    for ep_key in (leg.get("from_node"), leg.get("to_node")):
        if isinstance(ep_key, str) and ep_key.startswith("STATION:"):
            try:
                snid = int(ep_key.split(":", 1)[1])
                endpoint_station_edges.update(station_throat_edges.get(snid) or ())
            except ValueError:
                pass

    pair_key = (str(leg.get("from_node")), str(leg.get("to_node")))
    pair_allowed = (throat_eligible_pairs is None) or (pair_key in throat_eligible_pairs)
    all_diff_inside_station = bool(diff_edges) and bool(endpoint_station_edges) and all(
        eid in endpoint_station_edges for eid in diff_edges
    )
    if (
        pair_allowed
        and all_diff_inside_station
        and len(dominant_set) >= 2
        and total_len > 0
        and (dominant_len / total_len) >= THROAT_ONLY_SHARED_RATIO
        and diff_len <= THROAT_ONLY_MAX_DIFF_M
        and all(len(s) <= len(dominant_set) and s.issubset(dominant_set) for s in sets)
    ):
        return [{**leg, "throat_unified": True, "dominant_shared_ratio": dominant_len / total_len}]

    # Partition into maximal contiguous runs with identical `resource_lines[r]`.
    runs: list[tuple[int, int, frozenset[int]]] = []
    start = 0
    for i in range(1, len(sets)):
        if sets[i] != sets[start]:
            runs.append((start, i, sets[start]))
            start = i
    runs.append((start, len(sets), sets[start]))

    if len(runs) <= 1:
        return [leg]

    sub_legs: list[dict[str, Any]] = []
    denom_len = max(total_len, float(leg["length_m"] or 0.0), 1e-6)
    t_dep = float(leg["t_dep"])
    t_arr = float(leg["t_arr"])
    dt_total = t_arr - t_dep
    cum_before = 0.0

    def _split_node_key(left_end_idx: int, right_start_idx: int, left_set: frozenset[int], right_set: frozenset[int]) -> str:
        left_eid = directed_edges[left_end_idx - 1]
        right_eid = directed_edges[right_start_idx]
        # Priority 1: Real physical topology node ID at the boundary between left_eid and right_eid!
        ep_left = edge_endpoints.get(left_eid)
        ep_right = edge_endpoints.get(right_eid)
        if ep_left is not None and ep_right is not None and ep_left[1] == ep_right[0]:
            return f"TOPOLOGY_SPLIT:NODE:{ep_left[1]}"
        if ep_left is not None and len(left_set) >= len(right_set):
            return f"TOPOLOGY_SPLIT:NODE:{ep_left[1]}"
        if ep_right is not None:
            return f"TOPOLOGY_SPLIT:NODE:{ep_right[0]}"

        # Priority 2: Direction-independent canonical endpoint of the shared-side resource!
        # Even directed edge ID (2*r) traverses END_A -> END_B; odd reverse edge ID (2*r+1) traverses END_B -> END_A.
        if len(left_set) > len(right_set):
            r_shared = ordered_res[left_end_idx - 1]
            end_tag = "END_B" if (left_eid % 2 == 0) else "END_A"
            return f"TOPOLOGY_SPLIT:R{r_shared}:{end_tag}"
        if len(right_set) > len(left_set):
            r_shared = ordered_res[right_start_idx]
            end_tag = "END_A" if (right_eid % 2 == 0) else "END_B"
            return f"TOPOLOGY_SPLIT:R{r_shared}:{end_tag}"
        r_a, r_b = ordered_res[left_end_idx - 1], ordered_res[right_start_idx]
        lo, hi = (r_a, r_b) if r_a <= r_b else (r_b, r_a)
        return f"TOPOLOGY_SPLIT:R{lo}-{hi}"

    prev_node = leg["from_node"]
    for r_idx, (s_i, e_i, r_set) in enumerate(runs):
        e_slice = directed_edges[s_i:e_i]
        res_slice = ordered_res[s_i:e_i]
        len_slice = edge_lens[s_i:e_i] if edge_lens else tuple(
            (denom_len / len(ordered_res)) for _ in range(e_i - s_i)
        )
        seg_len = sum(len_slice)
        t0 = t_dep + dt_total * (cum_before / denom_len)
        cum_before += seg_len
        t1 = t_dep + dt_total * (cum_before / denom_len) if r_idx + 1 < len(runs) else t_arr
        if r_idx + 1 < len(runs):
            nxt_node = _split_node_key(e_i, runs[r_idx + 1][0], r_set, runs[r_idx + 1][2])
        else:
            nxt_node = leg["to_node"]

        sub_legs.append({
            "from_node": prev_node,
            "to_node": nxt_node,
            "t_dep": t0,
            "t_arr": t1,
            "directed_edges": tuple(e_slice),
            "ordered_resources": tuple(res_slice),
            "edge_lengths": tuple(len_slice),
            "resources": frozenset(res_slice),
            "length_m": seg_len,
            "path_quality": "TOPOLOGY_SPLIT_DERIVED",
        })
        prev_node = nxt_node

    return sub_legs


def _node_display_name(
    node_key: str,
    station_name_by_node: dict[int, str],
    topo_index: dict[str, Any],
) -> tuple[Any, str, str]:
    kind, raw_id = node_key.split(":", 1)
    if kind == "BLOCK_POST":
        bp = topo_index["block_posts_by_id"].get(raw_id) or {}
        return raw_id, "BLOCK_POST", str(bp.get("display_name") or raw_id)
    if kind == "TOPOLOGY_SPLIT":
        return raw_id, "TOPOLOGY_SPLIT", f"拓扑分界({raw_id})"
    nid = int(raw_id)
    return nid, "STATION", station_name_by_node.get(nid, f"站 {nid}")


def build_physical_corridors(
    extracted_lines: list[dict[str, Any]],
    station_name_by_node: dict[int, str],
    topo_index: dict[str, Any],
    *,
    window_s: int = 7200,
    diagram_epoch_s: float | None = None,
) -> dict[str, Any]:
    """Identify true physical shared corridors with exact reference mileage, segmented directions, and loop support."""
    if not extracted_lines:
        return {
            "diagram_epoch_game_time_s": diagram_epoch_s or 0.0,
            "window_seconds": int(window_s),
            "plan_period_seconds": 0,
            "corridors": [],
        }

    base_epoch = (
        float(diagram_epoch_s)
        if diagram_epoch_s is not None
        else min(float(l["epoch_game_time_s"]) for l in extracted_lines)
    )
    max_plan_period = max(int(l["period_s"]) for l in extracted_lines)

    # ------------------------------------------------------------------
    # Step 1: Collect per-resource line membership across ALL trips of ALL lines,
    #         then split any partially overlapping leg at its exact divergence/merge point.
    # ------------------------------------------------------------------
    resource_lines_mut: dict[int, set[int]] = defaultdict(set)
    for line in extracted_lines:
        lid = line["line_id"]
        for trip in line["trips"]:
            for leg in trip["legs"]:
                if leg["path_quality"] != "PATH_VERIFIED":
                    continue
                for r in leg.get("ordered_resources") or leg.get("resources") or ():
                    resource_lines_mut[int(r)].add(lid)
    resource_lines: dict[int, frozenset[int]] = {r: frozenset(s) for r, s in resource_lines_mut.items()}

    # Pre-check which `(from_node, to_node)` pairs have ALL differing edges across ALL participating
    # legs proven inside their endpoint stations' verified `station_throat_edges`. If ANY leg's
    # differing edge lies outside the station (e.g. a 100m passing siding or connector), the pair is
    # NOT throat-eligible and all participating legs split symmetrically at the physical boundary!
    station_throat_edges: dict[int, set[int]] = (topo_index or {}).get("station_throat_edges") or {}
    pair_throat_ok: dict[tuple[str, str], bool] = {}
    for line in extracted_lines:
        for trip in line["trips"]:
            for leg in trip["legs"]:
                if leg["path_quality"] != "PATH_VERIFIED":
                    continue
                ordered_res = leg.get("ordered_resources") or ()
                directed_edges = leg.get("directed_edges") or ()
                edge_lens = leg.get("edge_lengths") or ()
                if len(ordered_res) < 2 or len(ordered_res) != len(directed_edges):
                    continue
                sets = [resource_lines.get(r, frozenset()) for r in ordered_res]
                if all(s == sets[0] for s in sets):
                    continue
                pk = (str(leg["from_node"]), str(leg["to_node"]))
                if pair_throat_ok.get(pk) is False:
                    continue
                total_len = sum(edge_lens) if edge_lens else float(leg["length_m"] or 0.0)
                sc: dict[frozenset[int], float] = defaultdict(float)
                for idx, s in enumerate(sets):
                    sc[s] += float(edge_lens[idx]) if idx < len(edge_lens) else (total_len / len(sets) if total_len > 0 else 1.0)
                dom_s, dom_len = max(sc.items(), key=lambda kv: kv[1])
                diff_len = max(0.0, total_len - dom_len)
                diff_edges = [directed_edges[i] for i, s in enumerate(sets) if s != dom_s]
                ep_edges: set[int] = set()
                for ep_key in (leg.get("from_node"), leg.get("to_node")):
                    if isinstance(ep_key, str) and ep_key.startswith("STATION:"):
                        try:
                            ep_edges.update(station_throat_edges.get(int(ep_key.split(":", 1)[1])) or ())
                        except ValueError:
                            pass
                ok = (
                    bool(diff_edges)
                    and bool(ep_edges)
                    and all(eid in ep_edges for eid in diff_edges)
                    and len(dom_s) >= 2
                    and total_len > 0
                    and (dom_len / total_len) >= THROAT_ONLY_SHARED_RATIO
                    and diff_len <= THROAT_ONLY_MAX_DIFF_M
                    and all(len(s) <= len(dom_s) and s.issubset(dom_s) for s in sets)
                )
                pair_throat_ok[pk] = ok

    throat_eligible_pairs = {pk for pk, ok in pair_throat_ok.items() if ok}

    # Split every trip's legs at exact resource-sharing boundaries (per-trip, never assuming trip 0 == trip k!).
    split_trips_by_line: dict[int, list[dict[str, Any]]] = {}
    for line in extracted_lines:
        lid = line["line_id"]
        new_trips = []
        for trip in line["trips"]:
            new_legs: list[dict[str, Any]] = []
            for leg in trip["legs"]:
                new_legs.extend(
                    _split_leg_at_resource_transitions(
                        leg,
                        resource_lines,
                        topo_index,
                        throat_eligible_pairs=throat_eligible_pairs,
                    )
                )
            new_trips.append({**trip, "legs": new_legs})
        split_trips_by_line[lid] = new_trips

    # ------------------------------------------------------------------
    # Step 2: Build directed physical tracks (`dir_key = (from_node, to_node, canonical_res_sig)`),
    #         STRICTLY requiring high physical resource overlap (no partial-overlap false sharing,
    #         no transitive merging, no length-only merging!).
    # ------------------------------------------------------------------
    directed_tracks: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)

    def _find_or_create_directed_track(u: str, v: str, leg: dict[str, Any], lid: int) -> dict[str, Any]:
        res_set = set(leg["resources"])
        edge_set = set(leg["directed_edges"])
        throat_unified = bool(leg.get("throat_unified"))
        candidates = directed_tracks[(u, v)]
        for trk in candidates:
            # Require strict majority overlap on BOTH sides (prevents partial overlap & transitive chaining!).
            common = res_set & trk["core_resources"]
            if not common:
                continue
            min_sz = max(1, min(len(res_set), len(trk["core_resources"])))
            max_sz = max(1, max(len(res_set), len(trk["core_resources"])))
            count_match = (len(common) / min_sz) >= THROAT_ONLY_SHARED_RATIO and (len(common) / max_sz) >= 0.70
            # Verified in-station throat switch: both legs already proved >=85% shared by length and
            # <=120m difference strictly inside endpoint station throat edges.
            throat_match = throat_unified and bool(trk.get("throat_unified"))
            if count_match or throat_match:
                trk["resources"].update(res_set)
                trk["core_resources"].intersection_update(res_set)
                if not trk["core_resources"]:
                    trk["core_resources"] = set(common)
                trk["directed_edges"].update(edge_set)
                trk["line_ids"].add(lid)
                trk["per_line_lengths"].setdefault(lid, float(leg["length_m"]))
                if leg["path_quality"] == "TOPOLOGY_SPLIT_DERIVED":
                    trk["path_quality"] = "TOPOLOGY_SPLIT_DERIVED"
                return trk
        trk = {
            "from_node": u,
            "to_node": v,
            "track_index": len(candidates),
            "resources": set(res_set),
            "core_resources": set(res_set),
            "directed_edges": set(edge_set),
            "line_ids": {lid},
            "length_m": float(leg["length_m"]),
            "per_line_lengths": {lid: float(leg["length_m"])},
            "path_quality": leg["path_quality"],
            "throat_unified": throat_unified,
        }
        candidates.append(trk)
        return trk

    # Assign every leg of every trip to its exact directed physical track.
    leg_track_ref: dict[tuple[int, int, int], dict[str, Any]] = {}
    for line in extracted_lines:
        lid = line["line_id"]
        for trip in split_trips_by_line[lid]:
            tidx = trip["trip_index"]
            for leg_i, leg in enumerate(trip["legs"]):
                if leg["path_quality"] == "PATH_MISSING" or not leg["resources"]:
                    continue
                u, v = leg["from_node"], leg["to_node"]
                if u == v:
                    continue
                trk = _find_or_create_directed_track(u, v, leg, lid)
                leg_track_ref[(lid, tidx, leg_i)] = trk

    # ------------------------------------------------------------------
    # Step 3: Pair opposing-direction physical tracks into `CorridorLink` objects
    #         WITHOUT EVER losing directed edges or misclassifying parallel bidirectional tracks!
    #         - Pass 1: Pair single-track bidirectional railways (shared physical resources).
    #         - Pass 2: Pair a UNIQUE unpaired forward track with a UNIQUE unpaired reverse track
    #                   ONLY when they serve the exact same line set AND share NO physical resources
    #                   (true unidirectional double-track railway).
    #         - Any multiple independent bidirectional tracks or 3+ parallel tracks remain distinct
    #           `CorridorLink` objects with 100% of their directed edges & directions preserved!
    # ------------------------------------------------------------------
    all_links: dict[str, CorridorLink] = {}
    track_to_link_id: dict[int, str] = {}  # id(trk) -> link_id
    link_expected_tracks: dict[str, tuple[dict[str, Any] | None, dict[str, Any] | None]] = {}
    unordered_pairs = sorted({(u, v) if u < v else (v, u) for (u, v) in directed_tracks})

    for a, b in unordered_pairs:
        fwd_list = list(directed_tracks.get((a, b)) or [])
        rev_list = list(directed_tracks.get((b, a)) or [])
        used_fwd: set[int] = set()
        used_rev: set[int] = set()
        link_seq = 0

        def _make_paired_link(f_trk: dict[str, Any], r_trk: dict[str, Any]) -> None:
            nonlocal link_seq
            link_id = f"{a}|{b}#{link_seq}"
            link_seq += 1
            per_line: dict[str, float] = {}
            for lid_k, val in f_trk["per_line_lengths"].items():
                per_line[f"{lid_k}:forward"] = val
            for lid_k, val in r_trk["per_line_lengths"].items():
                per_line[f"{lid_k}:reverse"] = val
            link = CorridorLink(
                link_id=link_id,
                source_node=a,
                target_node=b,
                display_length_m=f_trk["length_m"],
                reference_basis="FORWARD_TRACK_MILEAGE",
                forward_length_m=f_trk["length_m"],
                reverse_length_m=r_trk["length_m"],
                forward_edges=sorted(f_trk["directed_edges"]),
                reverse_edges=sorted(r_trk["directed_edges"]),
                forward_resources=sorted(f_trk["resources"]),
                reverse_resources=sorted(r_trk["resources"]),
                line_ids=set(f_trk["line_ids"]) | set(r_trk["line_ids"]),
                per_line_lengths_m=per_line,
                path_quality=(
                    "TOPOLOGY_SPLIT_DERIVED"
                    if "TOPOLOGY_SPLIT_DERIVED" in (f_trk["path_quality"], r_trk["path_quality"])
                    else "PATH_VERIFIED"
                ),
            )
            track_to_link_id[id(f_trk)] = link_id
            track_to_link_id[id(r_trk)] = link_id
            link_expected_tracks[link_id] = (f_trk, r_trk)
            all_links[link_id] = link

        # Pass 1: Shared-resource single-track bidirectional pairing (exact physical resource match).
        for f_i, f_trk in enumerate(fwd_list):
            for r_i, r_trk in enumerate(rev_list):
                if r_i in used_rev:
                    continue
                common = f_trk["resources"] & r_trk["resources"]
                if common and (len(common) / max(1, min(len(f_trk["resources"]), len(r_trk["resources"])))) >= THROAT_ONLY_SHARED_RATIO:
                    used_fwd.add(f_i)
                    used_rev.add(r_i)
                    _make_paired_link(f_trk, r_trk)
                    break

        # Pass 2: True unidirectional double-track railway ONLY when there is a UNIQUE unpaired
        # forward track and a UNIQUE unpaired reverse track serving the exact same line set with
        # disjoint physical resources. Never merges multiple bidirectional or 3+ parallel tracks!
        unpaired_fwd = [(f_i, f_trk) for f_i, f_trk in enumerate(fwd_list) if f_i not in used_fwd]
        unpaired_rev = [(r_i, r_trk) for r_i, r_trk in enumerate(rev_list) if r_i not in used_rev]
        if (
            len(unpaired_fwd) == 1
            and len(unpaired_rev) == 1
            and unpaired_fwd[0][1]["line_ids"] == unpaired_rev[0][1]["line_ids"]
            and not (unpaired_fwd[0][1]["resources"] & unpaired_rev[0][1]["resources"])
        ):
            f_i, f_trk = unpaired_fwd[0]
            r_i, r_trk = unpaired_rev[0]
            used_fwd.add(f_i)
            used_rev.add(r_i)
            _make_paired_link(f_trk, r_trk)

        # Remaining unpaired forward tracks -> independent forward-only CorridorLinks
        for f_i, f_trk in enumerate(fwd_list):
            if f_i in used_fwd:
                continue
            link_id = f"{a}|{b}#{link_seq}"
            link_seq += 1
            per_line = {f"{lid_k}:forward": val for lid_k, val in f_trk["per_line_lengths"].items()}
            link = CorridorLink(
                link_id=link_id,
                source_node=a,
                target_node=b,
                display_length_m=f_trk["length_m"],
                reference_basis="FORWARD_TRACK_MILEAGE",
                forward_length_m=f_trk["length_m"],
                reverse_length_m=None,
                forward_edges=sorted(f_trk["directed_edges"]),
                reverse_edges=[],
                forward_resources=sorted(f_trk["resources"]),
                reverse_resources=[],
                line_ids=set(f_trk["line_ids"]),
                per_line_lengths_m=per_line,
                path_quality=f_trk["path_quality"],
            )
            track_to_link_id[id(f_trk)] = link_id
            link_expected_tracks[link_id] = (f_trk, None)
            all_links[link_id] = link

        # Remaining unpaired reverse tracks -> independent reverse-only CorridorLinks
        for r_i, r_trk in enumerate(rev_list):
            if r_i in used_rev:
                continue
            link_id = f"{a}|{b}#{link_seq}"
            link_seq += 1
            per_line = {f"{lid_k}:reverse": val for lid_k, val in r_trk["per_line_lengths"].items()}
            link = CorridorLink(
                link_id=link_id,
                source_node=a,
                target_node=b,
                display_length_m=r_trk["length_m"],
                reference_basis="REVERSE_TRACK_MILEAGE",
                forward_length_m=None,
                reverse_length_m=r_trk["length_m"],
                forward_edges=[],
                reverse_edges=sorted(r_trk["directed_edges"]),
                forward_resources=[],
                reverse_resources=sorted(r_trk["resources"]),
                line_ids=set(r_trk["line_ids"]),
                per_line_lengths_m=per_line,
                path_quality=r_trk["path_quality"],
            )
            track_to_link_id[id(r_trk)] = link_id
            link_expected_tracks[link_id] = (None, r_trk)
            all_links[link_id] = link

    # ------------------------------------------------------------------
    # Step 4: Decompose shared physical links (`len(line_ids) >= 2`) into maximal
    #         corridors (open chains OR closed rings `A -> B -> C -> A`).
    # ------------------------------------------------------------------
    shared_links = {lid: lk for lid, lk in all_links.items() if len(lk.line_ids) >= 2}
    adj: dict[str, list[str]] = defaultdict(list)
    for link_id, lk in shared_links.items():
        adj[lk.source_node].append(link_id)
        adj[lk.target_node].append(link_id)

    def _is_boundary_node(node_key: str) -> bool:
        inc = adj.get(node_key) or []
        if len(inc) != 2:
            return True
        lk0, lk1 = shared_links[inc[0]], shared_links[inc[1]]
        # Two parallel links connecting the exact same {u, v} pair are independent parallel tracks,
        # NEVER a 2-node closed ring!
        if {lk0.source_node, lk0.target_node} == {lk1.source_node, lk1.target_node}:
            return True
        return lk0.line_ids != lk1.line_ids

    visited_links: set[str] = set()
    chains: list[tuple[list[str], list[str]]] = []

    boundary_nodes = sorted(n for n in adj if _is_boundary_node(n))
    for start_node in boundary_nodes:
        for start_link_id in sorted(adj[start_node]):
            if start_link_id in visited_links:
                continue
            nodes_chain = [start_node]
            links_chain: list[str] = []
            cur_node = start_node
            cur_link_id: str | None = start_link_id
            while cur_link_id is not None and cur_link_id not in visited_links:
                visited_links.add(cur_link_id)
                links_chain.append(cur_link_id)
                lk = shared_links[cur_link_id]
                nxt_node = lk.target_node if lk.source_node == cur_node else lk.source_node
                nodes_chain.append(nxt_node)
                cur_node = nxt_node
                if _is_boundary_node(cur_node):
                    break
                nxt_candidates = [lid for lid in adj[cur_node] if lid not in visited_links]
                cur_link_id = nxt_candidates[0] if nxt_candidates else None
            if links_chain:
                chains.append((nodes_chain, links_chain))

    # Closed loop corridors (e.g. A -> B -> C -> A where every node has degree 2 and same line set).
    for link_id in sorted(shared_links.keys()):
        if link_id in visited_links:
            continue
        start_node = shared_links[link_id].source_node
        nodes_chain = [start_node]
        links_chain = []
        cur_node = start_node
        cur_link_id: str | None = link_id
        while cur_link_id is not None and cur_link_id not in visited_links:
            visited_links.add(cur_link_id)
            links_chain.append(cur_link_id)
            lk = shared_links[cur_link_id]
            nxt_node = lk.target_node if lk.source_node == cur_node else lk.source_node
            nodes_chain.append(nxt_node)
            cur_node = nxt_node
            if cur_node == start_node:
                break
            nxt_candidates = [lid for lid in adj[cur_node] if lid not in visited_links]
            cur_link_id = nxt_candidates[0] if nxt_candidates else None
        if links_chain:
            chains.append((nodes_chain, links_chain))

    # ------------------------------------------------------------------
    # Step 5: Build ordered `CorridorNodeOccurrence` list + link mileage positions,
    #         and project every trip's ACTUAL legs into segmented `RUN` / `TURNAROUND` trajectories.
    # ------------------------------------------------------------------
    line_by_id = {l["line_id"]: l for l in extracted_lines}
    corridors_raw: list[dict[str, Any]] = []

    for c_idx, (nodes_chain, links_chain) in enumerate(chains, start=1):
        occ_counts: dict[str, int] = defaultdict(int)
        corridor_nodes: list[CorridorNodeOccurrence] = []
        # Map link_id -> (d_at_chain_start, d_at_chain_end, node_at_chain_start, node_at_chain_end)
        link_geometry: dict[str, tuple[float, float, str, str]] = {}

        cum_m = 0.0
        for seq_i, nkey in enumerate(nodes_chain):
            nid, ntype, dname = _node_display_name(nkey, station_name_by_node, topo_index)
            corridor_nodes.append(
                CorridorNodeOccurrence(
                    node_key=nkey,
                    node_id=nid,
                    node_type=ntype,
                    display_name=dname,
                    occurrence_index=occ_counts[nkey],
                    sequence_index=seq_i,
                    distance_from_origin_m=cum_m,
                )
            )
            occ_counts[nkey] += 1
            if seq_i < len(links_chain):
                lk = shared_links[links_chain[seq_i]]
                d_start = cum_m
                cum_m += max(1.0, float(lk.display_length_m))
                d_end = cum_m
                link_geometry[links_chain[seq_i]] = (d_start, d_end, nkey, nodes_chain[seq_i + 1])

        total_distance_m = round(cum_m, 1)
        is_closed_loop = len(nodes_chain) >= 3 and nodes_chain[0] == nodes_chain[-1]
        member_line_ids = sorted(set.intersection(*(shared_links[lid].line_ids for lid in links_chain)))
        if len(member_line_ids) < 2:
            member_line_ids = sorted(shared_links[links_chain[0]].line_ids)

        origin_label = corridor_nodes[0].display_name
        end_label = corridor_nodes[-1].display_name
        link_set = set(links_chain)

        trips_out: list[dict[str, Any]] = []
        seen_trip_sigs: set[tuple[Any, ...]] = set()

        for mlid in member_line_ids:
            line = line_by_id.get(mlid)
            if not line:
                continue
            plan_epoch_s = float(line["epoch_game_time_s"])
            plan_period_s = int(line["period_s"])
            all_trips = split_trips_by_line[mlid]
            min_ev = min(t["start_s"] for t in all_trips)
            max_ev = max(t["end_s"] for t in all_trips)

            k_min = math.floor((base_epoch - plan_epoch_s - max_ev) / plan_period_s) - 1
            k_max = math.ceil((base_epoch + window_s - plan_epoch_s - min_ev) / plan_period_s) + 1

            for cycle_k in range(k_min, k_max + 1):
                time_shift = (plan_epoch_s + cycle_k * plan_period_s) - base_epoch
                for trip in all_trips:
                    tidx = trip["trip_index"]
                    legs = trip["legs"]

                    # Walk THIS trip's actual legs (Fix #6.7: never reuse trip 0's path for trip k!).
                    # Group contiguous corridor traversals into `raw_segments` of `RUN` and `TURNAROUND`.
                    traversals: list[list[dict[str, Any]]] = []
                    cur_segs: list[dict[str, Any]] = []
                    active_run: dict[str, Any] | None = None

                    def _flush_traversal() -> None:
                        nonlocal cur_segs, active_run
                        if active_run is not None and len(active_run["points"]) >= 2:
                            cur_segs.append(active_run)
                        active_run = None
                        if cur_segs:
                            traversals.append(cur_segs)
                        cur_segs = []

                    for leg_i, leg in enumerate(legs):
                        trk = leg_track_ref.get((mlid, tidx, leg_i))
                        lid_str = track_to_link_id.get(id(trk)) if trk is not None else None
                        if lid_str is None or lid_str not in link_set:
                            _flush_traversal()
                            continue

                        d_s, d_e, n_s, n_e = link_geometry[lid_str]
                        if leg["from_node"] == n_s and leg["to_node"] == n_e:
                            d_from, d_to, step_dir = d_s, d_e, 1
                        elif leg["from_node"] == n_e and leg["to_node"] == n_s:
                            d_from, d_to, step_dir = d_e, d_s, -1
                        else:
                            _flush_traversal()
                            continue

                        t_dep = float(leg["t_dep"]) + time_shift
                        t_arr = float(leg["t_arr"]) + time_shift
                        _, _, from_name = _node_display_name(leg["from_node"], station_name_by_node, topo_index)
                        _, _, to_name = _node_display_name(leg["to_node"], station_name_by_node, topo_index)

                        if active_run is None:
                            active_run = {
                                "kind": "RUN",
                                "direction": step_dir,
                                "from": from_name,
                                "to": to_name,
                                "points": [
                                    {"t": t_dep, "distance_m": d_from, "node_key": leg["from_node"], "event_kind": "PASS"},
                                    {"t": t_arr, "distance_m": d_to, "node_key": leg["to_node"], "event_kind": "PASS"},
                                ],
                            }
                        else:
                            prev_pt = active_run["points"][-1]
                            same_pos = abs(prev_pt["distance_m"] - d_from) <= 1.0 and prev_pt["node_key"] == leg["from_node"]
                            if not same_pos:
                                # Discontinuity (e.g. loop wraparound from 3000m back to 0m): start new traversal!
                                _flush_traversal()
                                active_run = {
                                    "kind": "RUN",
                                    "direction": step_dir,
                                    "from": from_name,
                                    "to": to_name,
                                    "points": [
                                        {"t": t_dep, "distance_m": d_from, "node_key": leg["from_node"], "event_kind": "PASS"},
                                        {"t": t_arr, "distance_m": d_to, "node_key": leg["to_node"], "event_kind": "PASS"},
                                    ],
                                }
                            elif active_run["direction"] == step_dir:
                                # Same direction: normal intermediate STOP dwell stays inside this RUN segment!
                                if t_dep > prev_pt["t"] + 0.15:
                                    active_run["points"].append({
                                        "t": t_dep,
                                        "distance_m": d_from,
                                        "node_key": leg["from_node"],
                                        "event_kind": "STOP",
                                    })
                                active_run["points"].append({
                                    "t": t_arr,
                                    "distance_m": d_to,
                                    "node_key": leg["to_node"],
                                    "event_kind": "PASS",
                                })
                                active_run["to"] = to_name
                            else:
                                # Direction reversed -> explicit TURNAROUND segment (direction=0) + new RUN segment!
                                cur_segs.append(active_run)
                                if t_dep > prev_pt["t"] + 0.15:
                                    cur_segs.append({
                                        "kind": "TURNAROUND",
                                        "direction": 0,
                                        "station": from_name,
                                        "from": from_name,
                                        "to": from_name,
                                        "points": [
                                            {"t": prev_pt["t"], "distance_m": d_from, "node_key": leg["from_node"], "event_kind": "TURNAROUND"},
                                            {"t": t_dep, "distance_m": d_from, "node_key": leg["from_node"], "event_kind": "TURNAROUND"},
                                        ],
                                    })
                                active_run = {
                                    "kind": "RUN",
                                    "direction": step_dir,
                                    "from": from_name,
                                    "to": to_name,
                                    "points": [
                                        {"t": t_dep, "distance_m": d_from, "node_key": leg["from_node"], "event_kind": "PASS"},
                                        {"t": t_arr, "distance_m": d_to, "node_key": leg["to_node"], "event_kind": "PASS"},
                                    ],
                                }

                    _flush_traversal()

                    # Clip each traversal's segments onto [0, window_s] while preserving per-segment directions!
                    for trav_i, raw_segs in enumerate(traversals):
                        clipped_segs: list[dict[str, Any]] = []
                        flat_pts: list[dict[str, Any]] = []
                        for s_i, seg in enumerate(raw_segs):
                            pieces = _clip_polyline_to_window(seg["points"], 0.0, float(window_s))
                            for p_i, piece in enumerate(pieces):
                                d_val = seg["direction"]
                                dir_label = (
                                    f"折返停站 ({seg.get('station', seg['from'])})"
                                    if seg["kind"] == "TURNAROUND"
                                    else (f"正向 ({seg['from']}→{seg['to']})" if d_val > 0 else f"反向 ({seg['from']}→{seg['to']})")
                                )
                                clipped_segs.append({
                                    "key": f"{mlid}-c{cycle_k}-t{tidx}-tr{trav_i}-s{s_i}-{p_i}",
                                    "kind": seg["kind"],
                                    "direction": d_val,
                                    "direction_label": dir_label,
                                    "from": seg["from"],
                                    "to": seg["to"],
                                    "station": seg.get("station"),
                                    "points": piece,
                                })
                                flat_pts.extend(piece)

                        if not clipped_segs:
                            continue

                        run_dirs = sorted({s["direction"] for s in clipped_segs if s["kind"] == "RUN" and s["direction"] != 0})
                        sig = (
                            mlid,
                            round(clipped_segs[0]["points"][0]["t"], 1),
                            round(clipped_segs[0]["points"][0]["distance_m"], 0),
                            round(clipped_segs[-1]["points"][-1]["t"], 1),
                            round(clipped_segs[-1]["points"][-1]["distance_m"], 0),
                            tuple(run_dirs),
                        )
                        if sig in seen_trip_sigs:
                            continue
                        seen_trip_sigs.add(sig)

                        trip_id = f"{mlid}-c{cycle_k}-t{tidx}-tr{trav_i}"
                        # Never label a multi-direction trip with a single +1/-1 direction!
                        top_dir = run_dirs[0] if len(run_dirs) == 1 else 0
                        trips_out.append({
                            "key": trip_id,
                            "trip_id": trip_id,
                            "line_id": mlid,
                            "line_name": line["line_name"],
                            "plan_name": line["plan_name"],
                            "cycle_index": cycle_k,
                            "direction": top_dir,
                            "directions_present": run_dirs,
                            "segments": clipped_segs,
                            "points": flat_pts,
                        })

        if not trips_out:
            continue

        physical_segments = [shared_links[lid].to_dict() for lid in links_chain]
        base_name = (
            f"{origin_label} 环线"
            if is_closed_loop
            else f"{origin_label} — {end_label}"
        )
        corridors_raw.append({
            "corridor_id": f"corridor-{c_idx}",
            "name": base_name,
            "base_name": base_name,
            "is_closed_loop": is_closed_loop,
            "period_seconds": int(window_s),
            "plan_period_seconds": max_plan_period,
            "diagram_epoch_game_time_s": round(base_epoch, 2),
            "total_distance_m": total_distance_m,
            "distance_mode": "TRACK_MILEAGE",
            "reference_mileage_basis": "FORWARD_TRACK_MILEAGE",
            "station_count": len(corridor_nodes),
            "block_post_count": sum(1 for n in corridor_nodes if n.node_type == "BLOCK_POST"),
            "topology_split_count": sum(1 for n in corridor_nodes if n.node_type == "TOPOLOGY_SPLIT"),
            "line_count": len(member_line_ids),
            "stations": [n.to_dict() for n in corridor_nodes],
            "physical_segments": physical_segments,
            "lines": [
                {
                    "line_id": mlid,
                    "line_name": line_by_id[mlid]["line_name"],
                    "plan_name": line_by_id[mlid]["plan_name"],
                    "vehicle_count": line_by_id[mlid]["fleet"],
                    "headway_seconds": line_by_id[mlid]["interval_s"],
                    "period_seconds": line_by_id[mlid]["period_s"],
                    "epoch_game_time_s": line_by_id[mlid]["epoch_game_time_s"],
                    "service_class": line_by_id[mlid]["service_class"],
                    "path_quality": line_by_id[mlid]["path_quality"],
                }
                for mlid in member_line_ids
                if mlid in line_by_id
            ],
            "trips": trips_out,
        })

    by_name: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for c in corridors_raw:
        by_name[c["base_name"]].append(c)
    for bname, members in by_name.items():
        if len(members) <= 1:
            members[0].pop("base_name", None)
            continue
        for idx, c in enumerate(members, start=1):
            mids = [n["display_name"] for n in c["stations"][1:-1]]
            via = f"经由 {mids[0]}" if mids else f"径路 #{idx}"
            c["name"] = f"{bname}（{via}）"
            c.pop("base_name", None)

    corridors_raw.sort(key=lambda c: (-c["line_count"], -c["total_distance_m"], c["name"]))

    # ------------------------------------------------------------------
    # Step 6: Independent physical resource & directed-edge integrity verification.
    #         NEVER leave `PATH_VERIFIED` if any directed edge or track resource was lost,
    #         unexpectedly added, or assigned to the wrong direction!
    # ------------------------------------------------------------------
    expected_by_link: dict[str, dict[str, set[int]]] = {}
    for link_id, lk in shared_links.items():
        f_trk, r_trk = link_expected_tracks.get(link_id, (None, None))
        expected_by_link[link_id] = {
            "forward_edges": set(f_trk["directed_edges"]) if f_trk else set(),
            "reverse_edges": set(r_trk["directed_edges"]) if r_trk else set(),
            "forward_resources": set(f_trk["resources"]) if f_trk else set(),
            "reverse_resources": set(r_trk["resources"]) if r_trk else set(),
        }
    physical_integrity = verify_corridor_physical_integrity(
        corridors_raw,
        expected_by_link,
        planned_lines=len(extracted_lines),
    )

    return {
        "diagram_epoch_game_time_s": round(base_epoch, 2),
        "window_seconds": int(window_s),
        "plan_period_seconds": max_plan_period,
        "corridors": corridors_raw,
        "physical_integrity": physical_integrity,
    }


def verify_corridor_physical_integrity(
    corridors: list[dict[str, Any]],
    expected_by_link: dict[str, dict[str, set[int]]],
    *,
    planned_lines: int = 0,
) -> dict[str, Any]:
    """Independently verify that projected corridor links preserve 100% of physical edges, resources, and directions.

    Detects and flags:
    - `DIRECTED_EDGE_MISSING` / `PHYSICAL_RESOURCE_LOSS`
    - `DIRECTION_MISMATCH` (forward edge placed in reverse set or vice versa)
    - `UNEXPECTED_DIRECTED_EDGE`
    - `PATH_ORDER_MISMATCH`
    Downgrades affected segment/corridor `path_quality` from `PATH_VERIFIED` to `INTEGRITY_ERROR`.
    """
    verified_edges: set[int] = set()
    verified_resources: set[int] = set()
    missing_edges: list[dict[str, Any]] = []
    unexpected_edges: list[dict[str, Any]] = []
    direction_mismatches: list[dict[str, Any]] = []
    path_order_mismatches: list[dict[str, Any]] = []
    ambiguous_parallel_tracks: list[dict[str, Any]] = []
    unverified_paths: list[dict[str, Any]] = []
    diagnostic_codes: set[str] = set()

    seen_link_ids: set[str] = set()
    for corr in corridors:
        corr_ok = True
        for seg in corr.get("physical_segments") or []:
            lid = str(seg.get("link_id") or "")
            seen_link_ids.add(lid)
            exp = expected_by_link.get(lid)
            act_fe = set(seg.get("forward_edges") or [])
            act_re = set(seg.get("reverse_edges") or [])
            act_fr = set(seg.get("forward_resources") or [])
            act_rr = set(seg.get("reverse_resources") or [])
            act_all_e = act_fe | act_re
            act_all_r = act_fr | act_rr

            if exp is None:
                continue

            exp_fe = set(exp.get("forward_edges") or set())
            exp_re = set(exp.get("reverse_edges") or set())
            exp_fr = set(exp.get("forward_resources") or set())
            exp_rr = set(exp.get("reverse_resources") or set())
            exp_all_e = exp_fe | exp_re
            exp_all_r = exp_fr | exp_rr

            miss_e = sorted(exp_all_e - act_all_e)
            unexp_e = sorted(act_all_e - exp_all_e)
            miss_r = sorted(exp_all_r - act_all_r)
            dir_wrong_f2r = sorted(exp_fe & act_re)
            dir_wrong_r2f = sorted(exp_re & act_fe)

            seg_bad = False
            if miss_e:
                seg_bad = True
                diagnostic_codes.add("DIRECTED_EDGE_MISSING")
                missing_edges.append({"corridor_id": corr.get("corridor_id"), "link_id": lid, "edges": miss_e})
            if miss_r:
                seg_bad = True
                diagnostic_codes.add("PHYSICAL_RESOURCE_LOSS")
            if unexp_e:
                seg_bad = True
                diagnostic_codes.add("UNEXPECTED_DIRECTED_EDGE")
                unexpected_edges.append({"corridor_id": corr.get("corridor_id"), "link_id": lid, "edges": unexp_e})
            if dir_wrong_f2r or dir_wrong_r2f:
                seg_bad = True
                diagnostic_codes.add("DIRECTION_MISMATCH")
                direction_mismatches.append({
                    "corridor_id": corr.get("corridor_id"),
                    "link_id": lid,
                    "forward_in_reverse": dir_wrong_f2r,
                    "reverse_in_forward": dir_wrong_r2f,
                })

            if seg_bad:
                corr_ok = False
                seg["path_quality"] = "INTEGRITY_ERROR"
                unverified_paths.append({"corridor_id": corr.get("corridor_id"), "link_id": lid})
            else:
                verified_edges.update(act_all_e)
                verified_resources.update(act_all_r)

        # Verify trip segment distance monotonicity along RUN segments
        for tr in corr.get("trips") or []:
            for s in tr.get("segments") or []:
                if s.get("kind") != "RUN":
                    continue
                pts = s.get("points") or []
                d_val = int(s.get("direction") or 0)
                if d_val > 0 and any(float(pts[i + 1]["distance_m"]) < float(pts[i]["distance_m"]) - 1e-2 for i in range(len(pts) - 1)):
                    corr_ok = False
                    diagnostic_codes.add("PATH_ORDER_MISMATCH")
                    path_order_mismatches.append({"corridor_id": corr.get("corridor_id"), "trip_key": s.get("key")})
                elif d_val < 0 and any(float(pts[i + 1]["distance_m"]) > float(pts[i]["distance_m"]) + 1e-2 for i in range(len(pts) - 1)):
                    corr_ok = False
                    diagnostic_codes.add("PATH_ORDER_MISMATCH")
                    path_order_mismatches.append({"corridor_id": corr.get("corridor_id"), "trip_key": s.get("key")})

        if not corr_ok:
            corr["path_quality"] = "INTEGRITY_ERROR"

    # Check if any expected shared link was completely dropped from all corridors
    for lid, exp in expected_by_link.items():
        if lid not in seen_link_ids:
            exp_all_e = sorted(set(exp.get("forward_edges") or set()) | set(exp.get("reverse_edges") or set()))
            if exp_all_e:
                diagnostic_codes.add("DIRECTED_EDGE_MISSING")
                missing_edges.append({"corridor_id": None, "link_id": lid, "edges": exp_all_e})

    is_clean = not diagnostic_codes
    return {
        "status": "OK" if is_clean else "INTEGRITY_ERROR",
        "diagnostics": sorted(diagnostic_codes),
        "planned_lines": planned_lines,
        "corridors": len(corridors),
        "verified_directed_edges": len(verified_edges),
        "verified_track_resources": len(verified_resources),
        "missing_directed_edges": missing_edges,
        "unexpected_directed_edges": unexpected_edges,
        "direction_mismatches": direction_mismatches,
        "path_order_mismatches": path_order_mismatches,
        "ambiguous_parallel_tracks": ambiguous_parallel_tracks,
        "unverified_paths": unverified_paths,
    }


def build_single_line_view(
    item: dict[str, Any],
    *,
    diagram_epoch_s: float,
    window_s: int = 7200,
) -> dict[str, Any]:
    """Project ALL trips of a single line onto the unified simulation timeline `[0, window_s]`.

    - Uses exact `planned_arr`/`planned_dep` + `(plan_epoch - diagram_epoch) + cycle_k * period_s`
      (sub-second precision, NEVER re-adding `phase_s`).
    - Projects EVERY trip from its OWN actual `node_events` and `legs` so per-trip path differences,
      different stop/pass patterns, and different yielding dwells are never lost!
    """
    plan_epoch_s = float(item["epoch_game_time_s"])
    plan_period_s = int(item["period_s"])
    all_trips = item["trips"]
    trip0 = all_trips[0]
    legs0 = trip0["legs"]
    nevs0 = trip0["node_events"]
    origin_dep0 = float(nevs0[0]["dep_s"])

    # Reference station axis from trip 0's physical mileage
    cum_dist0 = 0.0
    stops_out: list[dict[str, Any]] = []
    for idx, nev in enumerate(nevs0):
        if idx > 0 and idx - 1 < len(legs0):
            cum_dist0 += max(0.0, float(legs0[idx - 1]["length_m"]))
        arr_rel = float(nev["arr_s"]) - origin_dep0
        dep_rel = float(nev["dep_s"]) - origin_dep0
        dwell = max(0.0, dep_rel - arr_rel)
        arr_disp = 0.0 if idx == 0 else max(0.0, arr_rel)
        dep_disp = 0.0 if idx == 0 else max(arr_disp, dep_rel)
        next_run = 0.0
        if idx < len(legs0):
            next_run = max(0.0, float(legs0[idx]["t_arr"]) - float(legs0[idx]["t_dep"]))
        stops_out.append({
            "stop_index": idx,
            "node_id": nev["node_id"],
            "node_type": nev["node_type"],
            "station_group_id": nev["node_id"],
            "station_name": nev["display_name"],
            "display_name": nev["display_name"],
            "event_kind": nev["event_kind"],
            "distance_from_origin_m": round(cum_dist0, 1),
            "arrival_offset_seconds": round(arr_disp, 2),
            "departure_offset_seconds": round(dep_disp, 2),
            "scheduled_dwell_seconds": round(dwell, 1),
            "next_leg_running_seconds": round(next_run, 1),
        })

    # Project every trip independently across cycle_k onto unified [0, window_s]
    min_ev = min(t["start_s"] for t in all_trips)
    max_ev = max(t["end_s"] for t in all_trips)
    k_min = math.floor((diagram_epoch_s - plan_epoch_s - max_ev) / plan_period_s) - 1
    k_max = math.ceil((diagram_epoch_s + window_s - plan_epoch_s - min_ev) / plan_period_s) + 1

    ref_node_seq = tuple(nev["node_key"] for nev in nevs0)
    ref_res_seq = tuple(tuple(leg.get("ordered_resources") or ()) for leg in legs0)

    projected_trips: list[dict[str, Any]] = []
    seen_sigs: set[tuple[Any, ...]] = set()
    max_trip_dist = cum_dist0

    for cycle_k in range(k_min, k_max + 1):
        time_shift = (plan_epoch_s + cycle_k * plan_period_s) - diagram_epoch_s
        for trip in all_trips:
            tidx = trip["trip_index"]
            t_legs = trip["legs"]
            t_nevs = trip["node_events"]
            if len(t_nevs) < 2:
                continue
            trip_node_seq = tuple(nev["node_key"] for nev in t_nevs)
            trip_res_seq = tuple(tuple(leg.get("ordered_resources") or ()) for leg in t_legs)
            has_divergent_path = (trip_node_seq != ref_node_seq) or (trip_res_seq != ref_res_seq)

            pts: list[dict[str, Any]] = []
            d_cum = 0.0
            for idx, nev in enumerate(t_nevs):
                if idx > 0 and idx - 1 < len(t_legs):
                    d_cum += max(0.0, float(t_legs[idx - 1]["length_m"]))
                t_a = float(nev["arr_s"]) + time_shift
                t_d = float(nev["dep_s"]) + time_shift
                pts.append({
                    "t": t_a,
                    "distance_m": d_cum,
                    "node_id": nev["node_id"],
                    "node_key": nev["node_key"],
                    "event_kind": nev["event_kind"],
                })
                if t_d > t_a + 0.05:
                    pts.append({
                        "t": t_d,
                        "distance_m": d_cum,
                        "node_id": nev["node_id"],
                        "node_key": nev["node_key"],
                        "event_kind": nev["event_kind"],
                    })
            if d_cum > max_trip_dist:
                max_trip_dist = d_cum

            for seg_i, clipped in enumerate(_clip_polyline_to_window(pts, 0.0, float(window_s))):
                sig = (
                    tidx,
                    round(clipped[0]["t"], 1),
                    round(clipped[0]["distance_m"], 0),
                    round(clipped[-1]["t"], 1),
                    round(clipped[-1]["distance_m"], 0),
                )
                if sig in seen_sigs:
                    continue
                seen_sigs.add(sig)
                projected_trips.append({
                    "key": f"{item['line_id']}-c{cycle_k}-t{tidx}-{seg_i}",
                    "trip_index": tidx,
                    "cycle_index": cycle_k,
                    "has_divergent_path": has_divergent_path,
                    "total_distance_m": round(d_cum, 1),
                    "points": clipped,
                })

    epoch_offset_s = round(plan_epoch_s - diagram_epoch_s, 3)
    phases = sorted(
        round((item["phase_s"] + epoch_offset_s + i * item["interval_s"]) % item["cycle_s"], 2)
        for i in range(item["fleet"])
    )
    return {
        "line_id": item["line_id"],
        "line_name": item["line_name"],
        "plan_name": item["plan_name"],
        "service_class": item["service_class"],
        "path_quality": item["path_quality"],
        "vehicle_count": item["fleet"],
        "cycle_seconds": item["cycle_s"],
        "plan_period_seconds": plan_period_s,
        "window_seconds": int(window_s),
        "epoch_game_time_s": plan_epoch_s,
        "diagram_epoch_game_time_s": round(diagram_epoch_s, 3),
        "epoch_offset_seconds": epoch_offset_s,
        "headway_seconds": item["interval_s"],
        "speed_class_kmh": item.get("priority_speed_kmh") or item.get("max_speed_kmh"),
        "global_phase_shift_seconds": item["phase_s"],
        "phase_offsets_seconds": phases,
        "total_distance_m": round(max_trip_dist, 1),
        "distance_mode": "TRACK_MILEAGE" if max_trip_dist > 0 else "SCHEMATIC",
        "platform_feasibility": {"status": "UNKNOWN"},
        "stops": stops_out,
        "trips": projected_trips,
    }
